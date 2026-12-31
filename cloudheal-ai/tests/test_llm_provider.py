import asyncio
import json

import pytest
from pydantic import ValidationError

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.evidence import (
    EvidenceLimits,
    PreparedEvidence,
    prepare_evidence,
    validate_prepared_evidence_bounds,
)
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.llm.providers.base import (
    LLMProvider,
    ProviderIncidentRequest,
    ProviderRemediationRequest,
)
from cloudheal_ai.planning.models import (
    EvidenceReference,
    RemediationProposal,
    RestartJustification,
)


def refresh_prepared_evidence_size(evidence: PreparedEvidence) -> PreparedEvidence:
    serialized_size = 0
    for _ in range(20):
        payload = evidence.model_dump(mode="json")
        payload["truncation"]["serialized_size"] = serialized_size
        next_size = len(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        )
        if next_size == serialized_size:
            break
        serialized_size = next_size
    truncation = evidence.truncation.model_copy(
        update={"serialized_size": serialized_size}
    )
    return evidence.model_copy(update={"truncation": truncation})


class FakeLLMProvider:
    async def generate_diagnosis(
        self,
        request: ProviderIncidentRequest,
    ) -> DiagnosisResult:
        return DiagnosisResult(
            summary="Deployment has unavailable replicas.",
            suspected_root_cause="Pods are not becoming ready.",
            confidence=0.85,
        )

    async def generate_remediation(
        self,
        request: ProviderRemediationRequest,
    ) -> RemediationProposal:
        return RemediationProposal(
            target_resource_key=request.target_resource_key,
            action="RESTART_DEPLOYMENT",
            rationale=request.diagnosis.suspected_root_cause,
            confidence=0.75,
            expected_outcome="Deployment may recover.",
            restart_justification=RestartJustification.REPLICA_DEGRADATION,
            evidence_references=[
                EvidenceReference(
                    source="kubernetes.deployment",
                    key="desired_replicas",
                ),
            ],
        )


async def exercise_provider(provider: LLMProvider) -> tuple[
    DiagnosisResult, RemediationProposal
]:
    context = IncidentContext(
        incident_id="incident-1",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
    )

    request = ProviderIncidentRequest.from_context(context)
    diagnosis = await provider.generate_diagnosis(request)
    remediation_request = ProviderRemediationRequest.from_context(
        context,
        diagnosis,
        request.prepared_evidence,
    )
    proposal = await provider.generate_remediation(remediation_request)

    return diagnosis, proposal


def test_provider_supports_diagnosis_and_remediation():
    diagnosis, proposal = asyncio.run(
        exercise_provider(FakeLLMProvider())
    )

    assert isinstance(diagnosis, DiagnosisResult)
    assert diagnosis.confidence == 0.85
    assert isinstance(proposal, RemediationProposal)
    assert proposal.action == "RESTART_DEPLOYMENT"
    assert proposal.target_resource_key == (
        "kubernetes:deployment:default:api"
    )


def test_async_mock_provider_satisfies_runtime_protocol():
    assert isinstance(FakeLLMProvider(), LLMProvider)


def test_provider_request_has_no_raw_context_and_rejects_extra_context():
    context = IncidentContext(
        incident_id="incident-1",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={
            "password": "do-not-send",
            "log": "Authorization: Bearer bearer-secret-value",
            "database": (
                "postgresql://dbuser:database-secret@db.example.com/app"
            ),
            "cookie_header": "Set-Cookie: session=cookie-secret; Secure",
        },
    )
    request = ProviderIncidentRequest.from_context(context)

    assert not hasattr(request, "context")
    assert request.target_resource_key == context.resource_key
    assert (
        request.prepared_evidence.metadata["resource_key"]
        == context.resource_key
    )
    assert "do-not-send" not in request.evidence_json
    assert "bearer-secret-value" not in request.evidence_json
    assert "database-secret" not in request.evidence_json
    assert "cookie-secret" not in request.evidence_json

    with pytest.raises(ValidationError):
        ProviderIncidentRequest(
            **request.model_dump(),
            context=context,
        )


def test_provider_requests_enforce_hard_evidence_limits():
    context = IncidentContext(
        incident_id="incident-2",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={f"field_{index}": index for index in range(120)},
    )
    request = ProviderIncidentRequest.from_context(context)

    assert request.prepared_evidence.truncation.count_exceeded is True
    assert len(request.prepared_evidence.items) <= 100
    assert len(request.evidence_json.encode("utf-8")) <= 32 * 1024
    assert len(
        json.dumps(request.to_payload(), separators=(",", ":")).encode(
            "utf-8"
        )
    ) <= 64 * 1024

    oversized_prepared = prepare_evidence(
        context,
        EvidenceLimits(max_items=120),
    )
    with pytest.raises(ValueError, match="item limit"):
        ProviderIncidentRequest.from_prepared_evidence(
            context.resource_key,
            oversized_prepared,
        )


def test_provider_boundary_rejects_manually_injected_unsanitized_evidence():
    context = IncidentContext(
        incident_id="incident-unsafe",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"message": "safe diagnostic text"},
    )
    prepared = prepare_evidence(context)
    unsafe_item = prepared.items[0].model_copy(
        update={"value": "password=not-redacted"}
    )
    unsafe = prepared.model_copy(update={"items": [unsafe_item]})
    unsafe_payload = unsafe.model_dump(mode="json")
    unsafe_size = len(
        json.dumps(
            unsafe_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    )
    unsafe_truncation = unsafe.truncation.model_copy(
        update={"serialized_size": unsafe_size}
    )
    unsafe = unsafe.model_copy(update={"truncation": unsafe_truncation})

    with pytest.raises(ValueError, match="values are not sanitized"):
        ProviderIncidentRequest.from_prepared_evidence(
            context.resource_key,
            unsafe,
        )


def test_provider_boundary_rejects_unsupported_evidence_without_stringifying():
    class UnsupportedValue:
        def __str__(self):
            raise AssertionError("unsupported evidence must not stringify")

    context = IncidentContext(
        incident_id="incident-unsafe",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"message": "safe diagnostic text"},
    )
    prepared = prepare_evidence(context)
    unsafe_item = prepared.items[0].model_copy(
        update={"value": UnsupportedValue()}
    )
    unsafe = prepared.model_copy(update={"items": [unsafe_item]})

    with pytest.raises(ValueError, match="unsupported value type"):
        ProviderIncidentRequest.from_prepared_evidence(
            context.resource_key,
            unsafe,
        )


def test_provider_request_is_immutable_and_requires_matching_identity():
    context = IncidentContext(
        incident_id="incident-3",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
    )
    request = ProviderIncidentRequest.from_context(context)

    with pytest.raises(ValidationError):
        request.target_resource_key = "kubernetes:deployment:default:other"

    with pytest.raises(ValidationError):
        ProviderIncidentRequest(
            target_resource_key="kubernetes:deployment:default:other",
            evidence_json=request.evidence_json,
        )


def test_remediation_request_contains_only_bounded_evidence_and_diagnosis():
    context = IncidentContext(
        incident_id="incident-4",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"log": "x" * 100_000},
    )
    diagnosis = DiagnosisResult(
        summary="The deployment is degraded.",
        suspected_root_cause="The available evidence is incomplete.",
        confidence=0.5,
    )
    request = ProviderRemediationRequest.from_context(context, diagnosis)
    payload = request.to_payload()

    assert request.target_resource_key == context.resource_key
    assert payload["diagnosis"]["summary"] == diagnosis.summary
    assert payload["evidence"]["truncation"]["size_exceeded"] is True
    assert "context" not in request.model_dump()
    assert len(request.evidence_json.encode("utf-8")) <= 32 * 1024
    assert len(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ) <= 64 * 1024


@pytest.mark.parametrize(
    "context_updates",
    [
        {"incident_id": "different-incident"},
        {"resource_key": "kubernetes:deployment:default:other"},
    ],
)
def test_remediation_request_rejects_evidence_from_another_incident(
    context_updates,
):
    original_context = IncidentContext(
        incident_id="incident-5",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
    )
    context_values = original_context.model_dump(mode="python")
    context_values.update(context_updates)
    supplied_context = IncidentContext.model_validate(context_values)
    prepared = prepare_evidence(original_context)
    diagnosis = DiagnosisResult(
        summary="The deployment is degraded.",
        suspected_root_cause="The available evidence is incomplete.",
        confidence=0.5,
    )

    with pytest.raises(
        ValueError,
        match="identity does not match",
    ):
        ProviderRemediationRequest.from_context(
            supplied_context,
            diagnosis,
            prepared,
        )


def test_prepared_evidence_rejects_secret_like_source_fields():
    context = IncidentContext(
        incident_id="incident-6",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"message": "safe diagnostic text"},
    )
    prepared = prepare_evidence(context)
    unsafe_item = prepared.items[0].model_copy(
        update={"source": "Bearer abc123456"}
    )
    unsafe = prepared.model_copy(update={"items": [unsafe_item]})
    unsafe = refresh_prepared_evidence_size(unsafe)

    with pytest.raises(ValueError, match="sources are not sanitized"):
        validate_prepared_evidence_bounds(unsafe)


def test_contradictions_cannot_contain_unsanitized_source_fields():
    context = IncidentContext(
        incident_id="incident-7",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"ready_replicas": 2},
        kubernetes={"deployment": {"ready_replicas": 1}},
    )
    prepared = prepare_evidence(context)
    payload = prepared.model_dump(mode="python")
    payload["contradictions"][0]["values"][0]["source"] = (
        "Bearer abc123456"
    )
    unsafe = PreparedEvidence.model_validate(payload)
    unsafe = refresh_prepared_evidence_size(unsafe)

    with pytest.raises(
        ValueError,
        match="contradictions are inconsistent",
    ):
        validate_prepared_evidence_bounds(unsafe)
