import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from groq import (
    APIConnectionError as GroqAPIConnectionError,
    APIError as GroqAPIError,
    APIStatusError as GroqAPIStatusError,
    APITimeoutError as GroqAPITimeoutError,
    AsyncGroq,
    AuthenticationError as GroqAuthenticationError,
    PermissionDeniedError as GroqPermissionDeniedError,
    RateLimitError as GroqRateLimitError,
)
from pydantic import SecretStr

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.exceptions import (
    MalformedProviderResponseError,
    ProviderAuthenticationError,
    ProviderClientError,
    ProviderError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
)
from cloudheal_ai.llm.providers import (
    GroqProvider,
    ProviderConfig,
    ProviderId,
    ProviderRegistry,
)
from cloudheal_ai.llm.providers.groq import (
    _normalize_groq_schema,
    _strict_response_format,
)
from cloudheal_ai.llm.providers.models import (
    ProviderIncidentRequest,
    ProviderRemediationRequest,
)
from cloudheal_ai.planning.models import (
    EvidenceReference,
    RemediationProposal,
    RestartJustification,
)


API_KEY = "unit-test-groq-key"
SAFE_EVIDENCE_SAMPLE = "unit-test-evidence-detail"


def make_config(
    *,
    timeout_seconds: float = 2.5,
) -> ProviderConfig:
    return ProviderConfig(
        provider_id=ProviderId.GROQ,
        model_name="test-groq-model",
        enabled=True,
        priority=0,
        timeout_seconds=timeout_seconds,
        api_key=SecretStr(API_KEY),
    )


def make_incident_request() -> ProviderIncidentRequest:
    context = IncidentContext(
        incident_id="groq-test",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={
            "message": SAFE_EVIDENCE_SAMPLE,
            "password": "do-not-send",
        },
    )
    return ProviderIncidentRequest.from_context(context)


def make_remediation_request() -> ProviderRemediationRequest:
    return ProviderRemediationRequest.from_context(
        IncidentContext(
            incident_id="groq-test",
            resource_key="kubernetes:deployment:default:api",
            status="OPEN",
            classification="DEPLOYMENT_DEGRADED",
        ),
        DiagnosisResult(
            summary="The deployment is degraded.",
            suspected_root_cause="The evidence is incomplete.",
            confidence=0.7,
        ),
    )


def make_diagnosis_json() -> str:
    return DiagnosisResult(
        summary="The deployment is degraded.",
        suspected_root_cause="The available evidence is incomplete.",
        confidence=0.7,
    ).model_dump_json()


def make_remediation_json() -> str:
    return RemediationProposal(
        target_resource_key="kubernetes:deployment:default:api",
        action=None,
        rationale="No safe restart is supported by the evidence.",
        confidence=0.5,
        expected_outcome="No recovery action is proposed.",
    ).model_dump_json()


def make_completion(content: str):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
            )
        ]
    )


def make_mock_client(content: str = "{}"):
    client = MagicMock(spec=AsyncGroq)
    client.chat.completions.create = AsyncMock(
        return_value=make_completion(content)
    )
    return client


def make_provider(client, config: ProviderConfig | None = None):
    selected_config = config or make_config()
    with patch(
        "cloudheal_ai.llm.providers.groq.AsyncGroq",
        return_value=client,
    ) as client_factory:
        provider = GroqProvider(selected_config)

    client_factory.assert_called_once_with(
        api_key=API_KEY,
        timeout=selected_config.timeout_seconds,
        max_retries=0,
    )
    return provider


def assert_strict_schema_objects(schema):
    if schema.get("type") == "object":
        properties = schema.get("properties", {})
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(properties)
        for property_schema in properties.values():
            assert_strict_schema_objects(property_schema)
    if "items" in schema:
        assert_strict_schema_objects(schema["items"])
    for branch in schema.get("anyOf", []):
        assert_strict_schema_objects(branch)


def schema_allows_evidence_source_index(
    schema,
    source: str,
    index: object,
) -> bool:
    evidence_reference = schema["properties"]["evidence_references"]["items"]
    for branch in evidence_reference["anyOf"]:
        source_schema = branch["properties"]["source"]
        if source not in source_schema["enum"]:
            continue
        index_schema = branch["properties"]["index"]
        if index_schema["type"] == "null":
            return index is None
        return (
            index_schema["type"] == "integer"
            and type(index) is int
            and index >= index_schema["minimum"]
        )
    return False


def test_groq_schema_normalizer_rejects_property_reference_cycle():
    schema = {
        "type": "object",
        "properties": {"node": {"$ref": "#/$defs/Node"}},
    }
    definitions = {
        "Node": {
            "type": "object",
            "properties": {"next": {"$ref": "#/$defs/Node"}},
        }
    }

    with pytest.raises(ValueError, match="Unsupported reference"):
        _normalize_groq_schema(schema, definitions)


def test_groq_schema_normalizer_rejects_array_item_reference_cycle():
    schema = {"type": "array", "items": {"$ref": "#/$defs/Node"}}
    definitions = {
        "Node": {
            "type": "object",
            "properties": {
                "children": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/Node"},
                }
            },
        }
    }

    with pytest.raises(ValueError, match="Unsupported reference"):
        _normalize_groq_schema(schema, definitions)


def test_groq_schema_normalizer_rejects_anyof_reference_cycle():
    schema = {"anyOf": [{"$ref": "#/$defs/Node"}, {"type": "null"}]}
    definitions = {
        "Node": {
            "type": "object",
            "properties": {
                "value": {"anyOf": [{"$ref": "#/$defs/Node"}]}
            },
        }
    }

    with pytest.raises(ValueError, match="Unsupported reference"):
        _normalize_groq_schema(schema, definitions)


def test_groq_schema_normalizer_resolves_non_recursive_reference():
    schema = {
        "type": "object",
        "properties": {"message": {"$ref": "#/$defs/Message"}},
    }
    definitions = {
        "Message": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
        }
    }

    assert _normalize_groq_schema(schema, definitions) == {
        "type": "object",
        "properties": {
            "message": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            }
        },
        "required": ["message"],
        "additionalProperties": False,
    }


def test_groq_provider_generates_validated_diagnosis_and_uses_config():
    client = make_mock_client(make_diagnosis_json())
    provider = make_provider(client)
    request = make_incident_request()

    result = asyncio.run(provider.generate_diagnosis(request))

    assert isinstance(result, DiagnosisResult)
    assert result.confidence == 0.7
    client.chat.completions.create.assert_awaited_once()
    call = client.chat.completions.create.await_args.kwargs
    assert call["model"] == "test-groq-model"
    response_format = call["response_format"]
    assert response_format["type"] == "json_schema"
    json_schema = response_format["json_schema"]
    assert json_schema["name"] == "DiagnosisResult"
    assert json_schema["strict"] is True
    schema = json_schema["schema"]
    assert_strict_schema_objects(schema)
    assert set(schema["required"]) == {
        "summary",
        "suspected_root_cause",
        "confidence",
        "contributing_factors",
        "supporting_evidence",
        "missing_information",
        "requires_human_review",
    }
    assert schema["properties"]["supporting_evidence"] == {
        "type": "array",
        "items": {"type": "string"},
    }
    assert call["temperature"] == 0
    assert call["max_completion_tokens"] == 1200
    prompt_content = call["messages"][1]["content"]
    assert "do-not-send" not in prompt_content
    assert SAFE_EVIDENCE_SAMPLE in prompt_content
    assert API_KEY not in prompt_content
    asyncio.run(provider.aclose())
    client.close.assert_awaited_once()


def test_groq_provider_generates_validated_remediation():
    client = make_mock_client(make_remediation_json())
    provider = make_provider(client)

    result = asyncio.run(
        provider.generate_remediation(make_remediation_request())
    )

    assert isinstance(result, RemediationProposal)
    assert result.action is None
    assert result.requires_human_review is True
    call = client.chat.completions.create.await_args.kwargs
    assert call["model"] == "test-groq-model"
    assert "diagnosis" in call["messages"][1]["content"]
    response_format = call["response_format"]
    assert response_format["type"] == "json_schema"
    json_schema = response_format["json_schema"]
    assert json_schema["name"] == "RemediationProposal"
    assert json_schema["strict"] is True
    schema = json_schema["schema"]
    assert_strict_schema_objects(schema)
    properties = schema["properties"]
    assert "action" in schema["required"]
    assert {"type": "null"} in properties["action"]["anyOf"]
    assert {
        "type": "string",
        "enum": ["RESTART_DEPLOYMENT"],
    } in properties["action"]["anyOf"]
    assert "restart_justification" in schema["required"]
    assert {"type": "null"} in properties["restart_justification"]["anyOf"]
    evidence_reference = properties["evidence_references"]["items"]
    assert set(evidence_reference) == {"anyOf"}
    non_indexed_branch, indexed_branch = evidence_reference["anyOf"]
    assert_strict_schema_objects(evidence_reference)
    non_indexed_properties = non_indexed_branch["properties"]
    assert set(non_indexed_properties["source"]["enum"]) == {
        "context.evidence",
        "kubernetes.deployment",
    }
    assert non_indexed_properties["index"] == {"type": "null"}
    indexed_properties = indexed_branch["properties"]
    assert set(indexed_properties["source"]["enum"]) == {
        "kubernetes.pods",
        "kubernetes.events",
    }
    assert indexed_properties["index"] == {
        "type": "integer",
        "minimum": 0,
    }
    assert all(
        set(branch["required"]) == {"source", "index", "key"}
        and branch["additionalProperties"] is False
        for branch in evidence_reference["anyOf"]
    )
    assert "source/index mapping" in call["messages"][0]["content"]
    assert "actually supplied in the request" in call["messages"][0]["content"]
    assert "action and restart_justification to null" in (
        call["messages"][0]["content"]
    )
    assert "evidence_references to an empty list" in (
        call["messages"][0]["content"]
    )


def test_groq_provider_accepts_valid_restart_remediation_with_references():
    base_request = make_remediation_request()
    incident_request = make_incident_request()
    request = ProviderRemediationRequest(
        target_resource_key=base_request.target_resource_key,
        evidence_json=incident_request.evidence_json,
        diagnosis_json=base_request.diagnosis_json,
    )
    proposal = RemediationProposal(
        target_resource_key=request.target_resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica degradation is supported by the evidence.",
        confidence=0.6,
        expected_outcome="The deployment returns to its desired replica count.",
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="context.evidence",
                index=None,
                key="message",
            )
        ],
    )
    client = make_mock_client(proposal.model_dump_json())
    provider = make_provider(client)

    result = asyncio.run(provider.generate_remediation(request))

    assert isinstance(result, RemediationProposal)
    assert result.target_resource_key == request.target_resource_key
    assert result.action == "RESTART_DEPLOYMENT"
    assert result.evidence_references == proposal.evidence_references


@pytest.mark.parametrize(
    ("source", "index", "expected"),
    [
        ("context.evidence", None, True),
        ("kubernetes.deployment", None, True),
        ("kubernetes.pods", 0, True),
        ("kubernetes.events", 4, True),
        ("context.evidence", 0, False),
        ("kubernetes.deployment", 0, False),
        ("kubernetes.pods", None, False),
        ("kubernetes.events", -1, False),
        ("kubernetes.pods", True, False),
        ("unknown.source", None, False),
    ],
)
def test_groq_generated_schema_accepts_only_valid_evidence_source_indexes(
    source,
    index,
    expected,
):
    schema = _strict_response_format(RemediationProposal)["json_schema"][
        "schema"
    ]

    assert schema_allows_evidence_source_index(schema, source, index) is (
        expected
    )


@pytest.mark.parametrize(
    "content",
    [
        "not-json",
        '{"summary": "", "suspected_root_cause": "cause", "confidence": 2}',
        (
            '{"summary":"summary","suspected_root_cause":"cause",'
            '"confidence":0.7,"supporting_evidence":"not-a-list"}'
        ),
    ],
)
def test_groq_provider_rejects_malformed_diagnosis_responses(content):
    provider = make_provider(make_mock_client(content))

    with pytest.raises(MalformedProviderResponseError):
        asyncio.run(provider.generate_diagnosis(make_incident_request()))


@pytest.mark.parametrize(
    "completion",
    [
        SimpleNamespace(choices=[]),
        SimpleNamespace(choices=[SimpleNamespace()]),
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace())]
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=None))
            ]
        ),
    ],
)
def test_groq_provider_rejects_empty_or_incomplete_completion(completion):
    client = make_mock_client()
    client.chat.completions.create.return_value = completion
    provider = make_provider(client)

    with pytest.raises(
        MalformedProviderResponseError,
        match="Groq returned an invalid response",
    ) as error:
        asyncio.run(provider.generate_diagnosis(make_incident_request()))

    assert API_KEY not in str(error.value)
    assert "sensitive provider response" not in str(error.value)


def make_status_error(error_type, status_code: int):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(status_code, request=request)
    return error_type(
        "sensitive SDK error message",
        response=response,
        body={"secret": "sensitive provider response"},
    )


@pytest.mark.parametrize(
    ("sdk_error", "cloudheal_error", "safe_message"),
    [
        (
            make_status_error(GroqAuthenticationError, 401),
            ProviderAuthenticationError,
            "Groq authentication failed",
        ),
        (
            make_status_error(GroqPermissionDeniedError, 403),
            ProviderAuthenticationError,
            "Groq authentication failed",
        ),
        (
            make_status_error(GroqRateLimitError, 429),
            ProviderRateLimitError,
            "Groq rate limit exceeded",
        ),
        (
            make_status_error(GroqAPIStatusError, 503),
            ProviderServerError,
            "Groq service returned a server error",
        ),
        (
            make_status_error(GroqAPIStatusError, 408),
            ProviderTimeoutError,
            "Groq request timed out",
        ),
        (
            GroqAPIConnectionError(
                request=httpx.Request(
                    "POST",
                    "https://api.groq.com/openai/v1/chat/completions",
                )
            ),
            ProviderNetworkError,
            "Groq network request failed",
        ),
        (
            GroqAPITimeoutError(
                request=httpx.Request(
                    "POST",
                    "https://api.groq.com/openai/v1/chat/completions",
                )
            ),
            ProviderTimeoutError,
            "Groq request timed out",
        ),
    ],
)
def test_groq_provider_maps_sdk_failures_without_exposing_details(
    sdk_error,
    cloudheal_error,
    safe_message,
):
    client = make_mock_client()
    client.chat.completions.create.side_effect = sdk_error
    provider = make_provider(client)

    with pytest.raises(cloudheal_error) as error:
        asyncio.run(provider.generate_diagnosis(make_incident_request()))

    assert str(error.value) == safe_message
    assert "sensitive SDK error message" not in str(error.value)
    assert "sensitive provider response" not in str(error.value)


def test_groq_provider_maps_permanent_client_status():
    client = make_mock_client()
    client.chat.completions.create.side_effect = make_status_error(
        GroqAPIStatusError,
        400,
    )
    provider = make_provider(client)

    with pytest.raises(ProviderClientError, match="Groq rejected the request"):
        asyncio.run(provider.generate_diagnosis(make_incident_request()))


def test_groq_provider_rejects_malformed_remediation_json_without_echoing():
    client = make_mock_client(f'{{"private":"{API_KEY}"')
    provider = make_provider(client)

    with pytest.raises(MalformedProviderResponseError) as error:
        asyncio.run(
            provider.generate_remediation(make_remediation_request())
        )

    assert str(error.value) == (
        "Groq returned an invalid structured response"
    )
    assert API_KEY not in str(error.value)
    assert "private" not in str(error.value)


def test_groq_provider_rejects_remediation_for_a_different_resource():
    response = RemediationProposal(
        target_resource_key="kubernetes:deployment:other:api",
        action=None,
        rationale="No safe restart is supported by the evidence.",
        confidence=0.5,
        expected_outcome="No recovery action is proposed.",
    ).model_dump_json()
    provider = make_provider(make_mock_client(response))

    with pytest.raises(MalformedProviderResponseError) as error:
        asyncio.run(
            provider.generate_remediation(make_remediation_request())
        )

    assert str(error.value) == (
        "Groq returned a proposal for a different target resource"
    )


def test_groq_provider_maps_generic_sdk_error_without_exposing_details():
    sdk_error = GroqAPIError(
        f"SDK failed with {API_KEY} and {SAFE_EVIDENCE_SAMPLE}",
        request=httpx.Request(
            "POST",
            "https://api.groq.com/openai/v1/chat/completions",
        ),
        body={
            "api_key": API_KEY,
            "incident": SAFE_EVIDENCE_SAMPLE,
            "error": "sensitive provider response",
        },
    )
    client = make_mock_client()
    client.chat.completions.create.side_effect = sdk_error
    provider = make_provider(client)

    with pytest.raises(ProviderError) as error:
        asyncio.run(provider.generate_diagnosis(make_incident_request()))

    assert str(error.value) == "Groq provider request failed"
    assert API_KEY not in str(error.value)
    assert SAFE_EVIDENCE_SAMPLE not in str(error.value)
    assert "sensitive provider response" not in str(error.value)


def test_groq_provider_registers_with_existing_provider_registry():
    client = make_mock_client(make_diagnosis_json())
    provider = make_provider(client)
    registry = ProviderRegistry()

    registry.register(ProviderId.GROQ, provider)

    assert registry.get(ProviderId.GROQ) is provider
