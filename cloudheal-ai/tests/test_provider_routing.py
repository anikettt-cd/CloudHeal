import asyncio
import json

import pytest
from pydantic import SecretStr, ValidationError

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.exceptions import (
    ProviderAuthenticationError,
    ProviderClientError,
    ProviderConfigurationError,
    ProviderFallbackExhaustedError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from cloudheal_ai.orchestration.models import IncidentOrchestrationStatus
from cloudheal_ai.orchestration.service import IncidentOrchestrator
from cloudheal_ai.llm.providers import (
    LLMProvider,
    ProviderAttempt,
    ProviderConfig,
    ProviderFailureCategory,
    ProviderId,
    ProviderRegistry,
    ProviderRouter,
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


class StubProvider:
    def __init__(
        self,
        *,
        diagnosis_outcome,
        remediation_outcome=None,
    ):
        self.diagnosis_outcome = diagnosis_outcome
        self.remediation_outcome = remediation_outcome
        self.diagnosis_calls = 0
        self.remediation_calls = 0

    async def generate_diagnosis(
        self,
        request: ProviderIncidentRequest,
    ) -> DiagnosisResult:
        assert isinstance(request, ProviderIncidentRequest)
        self.diagnosis_calls += 1
        return await resolve(self.diagnosis_outcome)

    async def generate_remediation(
        self,
        request: ProviderRemediationRequest,
    ) -> RemediationProposal:
        assert isinstance(request, ProviderRemediationRequest)
        self.remediation_calls += 1
        return await resolve(self.remediation_outcome)


async def resolve(outcome):
    if isinstance(outcome, BaseException):
        raise outcome
    if callable(outcome):
        outcome = outcome()
    if asyncio.iscoroutine(outcome):
        return await outcome
    return outcome


def enabled_config(
    provider_id: ProviderId,
    *,
    priority: int,
    timeout_seconds: float = 1.0,
) -> ProviderConfig:
    return ProviderConfig(
        provider_id=provider_id,
        model_name="test-model",
        enabled=True,
        priority=priority,
        timeout_seconds=timeout_seconds,
        api_key=SecretStr("unit-test-placeholder"),
    )


def make_context() -> IncidentContext:
    return IncidentContext(
        incident_id="routing-test",
        resource_key="kubernetes:deployment:default:api",
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
    )


def make_diagnosis() -> DiagnosisResult:
    return DiagnosisResult(
        summary="The deployment is degraded.",
        suspected_root_cause="The available evidence is incomplete.",
        confidence=0.7,
    )


def make_proposal() -> RemediationProposal:
    return RemediationProposal(
        target_resource_key="kubernetes:deployment:default:api",
        action=None,
        rationale="No safe restart is supported by this test evidence.",
        confidence=0.5,
        expected_outcome="No recovery action is proposed.",
    )


def make_registry(**providers: StubProvider) -> ProviderRegistry:
    registry = ProviderRegistry()
    for provider_id, provider in providers.items():
        registry.register(ProviderId(provider_id), provider)
    return registry


def test_provider_config_loads_optional_keys_and_provider_settings():
    configs = [
        ProviderConfig.from_environment(provider_id, environ={})
        for provider_id in ProviderId
    ]

    assert len(configs) == 4
    assert all(not config.enabled for config in configs)
    assert [config.priority for config in configs] == [0, 1, 2, 3]
    assert [config.api_key_env for config in configs] == [
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "CEREBRAS_API_KEY",
        "OPENAI_API_KEY",
    ]

    groq = ProviderConfig.from_environment(
        ProviderId.GROQ,
        environ={
            "GROQ_API_KEY": "unit-test-placeholder",
            "GROQ_MODEL": "test-groq-model",
            "GROQ_PRIORITY": "4",
            "GROQ_TIMEOUT_SECONDS": "2.5",
        },
    )

    assert groq.enabled is True
    assert groq.model_name == "test-groq-model"
    assert groq.priority == 4
    assert groq.timeout_seconds == 2.5
    assert "unit-test-placeholder" not in repr(groq)
    assert "api_key" not in groq.model_dump()


def test_provider_config_rejects_enabled_provider_without_key():
    with pytest.raises(ProviderConfigurationError, match="GROQ_API_KEY"):
        ProviderConfig.from_environment(
            ProviderId.GROQ,
            model_name="test-model",
            enabled=True,
            environ={},
        )


def test_provider_config_rejects_invalid_timeout():
    with pytest.raises(ProviderConfigurationError, match="Invalid timeout"):
        ProviderConfig.from_environment(
            ProviderId.GROQ,
            model_name="test-model",
            enabled=False,
            environ={"GROQ_TIMEOUT_SECONDS": "nan"},
        )


def test_provider_registry_registers_retrieves_and_rejects_duplicates():
    provider = StubProvider(diagnosis_outcome=make_diagnosis())
    registry = ProviderRegistry()

    assert isinstance(provider, LLMProvider)
    registry.register(ProviderId.GROQ, provider)

    assert registry.get("groq") is provider
    assert registry.contains(ProviderId.GROQ)
    with pytest.raises(ProviderConfigurationError, match="already registered"):
        registry.register(ProviderId.GROQ, provider)


def test_router_uses_priority_order_and_retries_rate_limits_once():
    primary = StubProvider(
        diagnosis_outcome=ProviderRateLimitError("quota exhausted")
    )
    fallback = StubProvider(diagnosis_outcome=make_diagnosis())
    router = ProviderRouter(
        make_registry(groq=primary, gemini=fallback),
        [
            enabled_config(ProviderId.GEMINI, priority=10),
            enabled_config(ProviderId.GROQ, priority=0),
        ],
    )
    request = ProviderIncidentRequest.from_context(make_context())

    result = asyncio.run(router.generate_diagnosis(request))

    assert result == make_diagnosis()
    assert primary.diagnosis_calls == 1
    assert fallback.diagnosis_calls == 1


def test_router_records_primary_success_without_fallback():
    events: list[ProviderAttempt] = []
    primary = StubProvider(diagnosis_outcome=make_diagnosis())
    fallback = StubProvider(diagnosis_outcome=make_diagnosis())
    router = ProviderRouter(
        make_registry(groq=primary, gemini=fallback),
        [
            enabled_config(ProviderId.GROQ, priority=0),
            enabled_config(ProviderId.GEMINI, priority=1),
        ],
        attempt_observer=events.append,
    )

    result = asyncio.run(
        router.generate_diagnosis(
            ProviderIncidentRequest.from_context(make_context())
        )
    )

    assert result == make_diagnosis()
    assert primary.diagnosis_calls == 1
    assert fallback.diagnosis_calls == 0
    assert len(events) == 1
    assert events[0].provider_id == ProviderId.GROQ
    assert events[0].model_id == "test-model"
    assert events[0].attempt_number == 1
    assert events[0].success is True
    assert events[0].failure_category is None
    assert events[0].latency_seconds >= 0


def test_router_uses_all_four_default_provider_tiers():
    groq = StubProvider(
        diagnosis_outcome=ProviderRateLimitError("quota exhausted")
    )
    gemini = StubProvider(
        diagnosis_outcome=ProviderUnavailableError("temporary outage")
    )
    cerebras = StubProvider(
        diagnosis_outcome=ProviderServerError("temporary server failure")
    )
    openai = StubProvider(diagnosis_outcome=make_diagnosis())
    router = ProviderRouter(
        make_registry(
            groq=groq,
            gemini=gemini,
            cerebras=cerebras,
            openai=openai,
        ),
        [
            enabled_config(ProviderId.GROQ, priority=0),
            enabled_config(ProviderId.GEMINI, priority=1),
            enabled_config(ProviderId.CEREBRAS, priority=2),
            enabled_config(ProviderId.OPENAI, priority=3),
        ],
    )

    result = asyncio.run(
        router.generate_diagnosis(
            ProviderIncidentRequest.from_context(make_context())
        )
    )

    assert result == make_diagnosis()
    assert [
        groq.diagnosis_calls,
        gemini.diagnosis_calls,
        cerebras.diagnosis_calls,
        openai.diagnosis_calls,
    ] == [1, 1, 1, 1]


def test_router_falls_back_after_schema_invalid_remediation_response():
    events: list[ProviderAttempt] = []
    invalid = make_proposal().model_copy(
        update={"requires_human_review": False}
    )
    primary = StubProvider(
        diagnosis_outcome=make_diagnosis(),
        remediation_outcome=invalid,
    )
    fallback = StubProvider(
        diagnosis_outcome=make_diagnosis(),
        remediation_outcome=make_proposal(),
    )
    router = ProviderRouter(
        make_registry(groq=primary, gemini=fallback),
        [
            enabled_config(ProviderId.GROQ, priority=0),
            enabled_config(ProviderId.GEMINI, priority=1),
        ],
        attempt_observer=events.append,
    )
    context = make_context()
    request = ProviderRemediationRequest.from_context(
        context,
        make_diagnosis(),
    )

    result = asyncio.run(router.generate_remediation(request))

    assert result == make_proposal()
    assert result.requires_human_review is True
    assert primary.remediation_calls == 1
    assert fallback.remediation_calls == 1
    assert [event.attempt_number for event in events] == [1, 2]
    assert events[0].failure_category == (
        ProviderFailureCategory.MALFORMED_RESPONSE
    )
    assert events[1].success is True


def test_router_falls_back_after_malformed_diagnosis_response():
    primary = StubProvider(diagnosis_outcome={"summary": "invalid"})
    fallback = StubProvider(diagnosis_outcome=make_diagnosis())
    router = ProviderRouter(
        make_registry(groq=primary, gemini=fallback),
        [
            enabled_config(ProviderId.GROQ, priority=0),
            enabled_config(ProviderId.GEMINI, priority=1),
        ],
    )

    result = asyncio.run(
        router.generate_diagnosis(
            ProviderIncidentRequest.from_context(make_context())
        )
    )

    assert result == make_diagnosis()
    assert primary.diagnosis_calls == 1
    assert fallback.diagnosis_calls == 1


def test_router_falls_back_after_provider_schema_validation_error():
    with pytest.raises(ValidationError) as validation_error:
        DiagnosisResult.model_validate({"summary": "invalid"})
    primary = StubProvider(diagnosis_outcome=validation_error.value)
    fallback = StubProvider(diagnosis_outcome=make_diagnosis())
    router = ProviderRouter(
        make_registry(groq=primary, gemini=fallback),
        [
            enabled_config(ProviderId.GROQ, priority=0),
            enabled_config(ProviderId.GEMINI, priority=1),
        ],
    )

    result = asyncio.run(
        router.generate_diagnosis(
            ProviderIncidentRequest.from_context(make_context())
        )
    )

    assert result == make_diagnosis()
    assert primary.diagnosis_calls == 1
    assert fallback.diagnosis_calls == 1


@pytest.mark.parametrize(
    "failure",
    [
        ProviderNetworkError("network unavailable"),
        ConnectionError("connection refused"),
        ProviderServerError("temporary server failure"),
        ProviderTimeoutError("provider timed out"),
        ProviderUnavailableError("provider unavailable"),
    ],
)
def test_router_retries_retryable_provider_failures(failure):
    primary = StubProvider(diagnosis_outcome=failure)
    fallback = StubProvider(diagnosis_outcome=make_diagnosis())
    router = ProviderRouter(
        make_registry(groq=primary, openai=fallback),
        [
            enabled_config(ProviderId.GROQ, priority=0),
            enabled_config(ProviderId.OPENAI, priority=3),
        ],
    )

    result = asyncio.run(
        router.generate_diagnosis(
            ProviderIncidentRequest.from_context(make_context())
        )
    )

    assert result == make_diagnosis()
    assert primary.diagnosis_calls == 1
    assert fallback.diagnosis_calls == 1


def test_router_enforces_provider_specific_timeout_before_fallback():
    class SlowProvider(StubProvider):
        async def generate_diagnosis(
            self,
            request: ProviderIncidentRequest,
        ) -> DiagnosisResult:
            assert isinstance(request, ProviderIncidentRequest)
            self.diagnosis_calls += 1
            await asyncio.sleep(0.05)
            return make_diagnosis()

    primary = SlowProvider(diagnosis_outcome=make_diagnosis())
    fallback = StubProvider(diagnosis_outcome=make_diagnosis())
    router = ProviderRouter(
        make_registry(groq=primary, gemini=fallback),
        [
            enabled_config(
                ProviderId.GROQ,
                priority=0,
                timeout_seconds=0.001,
            ),
            enabled_config(ProviderId.GEMINI, priority=1),
        ],
    )

    result = asyncio.run(
        router.generate_diagnosis(
            ProviderIncidentRequest.from_context(make_context())
        )
    )

    assert result == make_diagnosis()
    assert primary.diagnosis_calls == 1
    assert fallback.diagnosis_calls == 1


@pytest.mark.parametrize(
    "failure",
    [
        ProviderAuthenticationError("credentials rejected"),
        ProviderClientError("permanent client error"),
    ],
)
def test_router_does_not_retry_permanent_provider_failures(failure):
    events: list[ProviderAttempt] = []
    primary = StubProvider(diagnosis_outcome=failure)
    fallback = StubProvider(diagnosis_outcome=make_diagnosis())
    router = ProviderRouter(
        make_registry(groq=primary, gemini=fallback),
        [
            enabled_config(ProviderId.GROQ, priority=0),
            enabled_config(ProviderId.GEMINI, priority=1),
        ],
        attempt_observer=events.append,
    )

    with pytest.raises(type(failure)):
        asyncio.run(
            router.generate_diagnosis(
                ProviderIncidentRequest.from_context(make_context())
            )
        )

    assert primary.diagnosis_calls == 1
    assert fallback.diagnosis_calls == 0
    assert len(events) == 1
    assert events[0].success is False
    assert events[0].failure_category == (
        ProviderFailureCategory.AUTHENTICATION
        if isinstance(failure, ProviderAuthenticationError)
        else ProviderFailureCategory.CLIENT_ERROR
    )


def test_router_skips_disabled_provider_and_exhaustion_is_bounded():
    events: list[ProviderAttempt] = []
    disabled = StubProvider(
        diagnosis_outcome=ProviderAuthenticationError("must not be called")
    )
    first = StubProvider(
        diagnosis_outcome=ProviderRateLimitError("rate limited")
    )
    second = StubProvider(
        diagnosis_outcome=ProviderServerError("server unavailable")
    )
    router = ProviderRouter(
        make_registry(groq=disabled, gemini=first, openai=second),
        [
            ProviderConfig(
                provider_id=ProviderId.GROQ,
                model_name="",
                enabled=False,
                priority=0,
            ),
            enabled_config(ProviderId.GEMINI, priority=1),
            enabled_config(ProviderId.OPENAI, priority=2),
        ],
        attempt_observer=events.append,
    )

    with pytest.raises(ProviderFallbackExhaustedError) as error:
        asyncio.run(
            router.generate_diagnosis(
                ProviderIncidentRequest.from_context(make_context())
            )
        )

    assert error.value.attempted_provider_ids == ("gemini", "openai")
    assert disabled.diagnosis_calls == 0
    assert first.diagnosis_calls == 1
    assert second.diagnosis_calls == 1
    assert [event.provider_id for event in events] == [
        ProviderId.GEMINI,
        ProviderId.OPENAI,
    ]
    assert [event.attempt_number for event in events] == [1, 2]
    assert [event.failure_category for event in events] == [
        ProviderFailureCategory.RATE_LIMIT,
        ProviderFailureCategory.SERVER_ERROR,
    ]
    assert len({event.provider_id for event in events}) == len(events)


def test_router_raises_controlled_error_when_no_provider_is_enabled():
    router = ProviderRouter(ProviderRegistry(), [])

    with pytest.raises(ProviderFallbackExhaustedError) as error:
        asyncio.run(
            router.generate_diagnosis(
                ProviderIncidentRequest.from_context(make_context())
            )
        )

    assert error.value.attempted_provider_ids == ()


def test_router_does_not_retry_invalid_cloudheal_input():
    events: list[ProviderAttempt] = []
    provider = StubProvider(diagnosis_outcome=make_diagnosis())
    router = ProviderRouter(
        make_registry(groq=provider),
        [enabled_config(ProviderId.GROQ, priority=0)],
        attempt_observer=events.append,
    )

    with pytest.raises(TypeError, match="ProviderIncidentRequest"):
        asyncio.run(router.generate_diagnosis(object()))

    invalid_request = ProviderIncidentRequest.from_context(
        make_context()
    ).model_copy(update={"evidence_json": "{}"})
    with pytest.raises(ValidationError):
        asyncio.run(router.generate_diagnosis(invalid_request))

    assert provider.diagnosis_calls == 0
    assert events == []


def test_router_does_not_bypass_deterministic_planning_safety():
    unsafe_recommendation = RemediationProposal(
        target_resource_key="kubernetes:deployment:default:api",
        action="RESTART_DEPLOYMENT",
        rationale="The deployment should be restarted.",
        confidence=0.6,
        expected_outcome="The deployment may recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="ready_replicas",
            ),
        ],
    )
    provider = StubProvider(
        diagnosis_outcome=make_diagnosis(),
        remediation_outcome=unsafe_recommendation,
    )
    router = ProviderRouter(
        make_registry(groq=provider),
        [enabled_config(ProviderId.GROQ, priority=0)],
    )

    result = asyncio.run(
        IncidentOrchestrator(router).run(make_context())
    )

    assert result.status == IncidentOrchestrationStatus.NO_ACTION
    assert result.proposal is not None
    assert result.proposal.action is None
    assert result.proposal.requires_human_review is True
    assert provider.diagnosis_calls == 1
    assert provider.remediation_calls == 1


def test_router_requires_enabled_adapters_to_be_registered():
    events: list[ProviderAttempt] = []
    router = ProviderRouter(
        ProviderRegistry(),
        [enabled_config(ProviderId.GROQ, priority=0)],
        attempt_observer=events.append,
    )

    with pytest.raises(ProviderConfigurationError, match="not registered"):
        asyncio.run(
            router.generate_diagnosis(
                ProviderIncidentRequest.from_context(make_context())
            )
        )

    assert events == []


def test_attempt_observability_excludes_credentials_and_request_content():
    secret_key = "unit-test-placeholder"
    sensitive_content = "incident-prompt-sensitive-marker"
    provider = StubProvider(
        diagnosis_outcome=ProviderRateLimitError(
            f"failed with {secret_key} {sensitive_content}"
        )
    )
    fallback = StubProvider(diagnosis_outcome=make_diagnosis())
    events: list[ProviderAttempt] = []
    router = ProviderRouter(
        make_registry(groq=provider, gemini=fallback),
        [
            enabled_config(ProviderId.GROQ, priority=0),
            enabled_config(ProviderId.GEMINI, priority=1),
        ],
        attempt_observer=events.append,
    )
    context = make_context().model_copy(
        update={
            "evidence": {
                "message": sensitive_content,
                "password": secret_key,
            }
        }
    )

    asyncio.run(
        router.generate_diagnosis(
            ProviderIncidentRequest.from_context(context)
        )
    )

    serialized_events = json.dumps(
        [event.model_dump(mode="json") for event in events],
        sort_keys=True,
    )
    assert secret_key not in serialized_events
    assert sensitive_content not in serialized_events
    assert all(
        set(event.model_dump())
        == {
            "provider_id",
            "model_id",
            "attempt_number",
            "success",
            "failure_category",
            "latency_seconds",
        }
        for event in events
    )


def test_observer_failure_does_not_discard_successful_provider_response():
    provider = StubProvider(diagnosis_outcome=make_diagnosis())

    def failing_observer(_attempt: ProviderAttempt) -> None:
        raise RuntimeError("observer failure")

    router = ProviderRouter(
        make_registry(groq=provider),
        [enabled_config(ProviderId.GROQ, priority=0)],
        attempt_observer=failing_observer,
    )

    result = asyncio.run(
        router.generate_diagnosis(
            ProviderIncidentRequest.from_context(make_context())
        )
    )

    assert result == make_diagnosis()
    assert provider.diagnosis_calls == 1


def test_observer_failure_does_not_interrupt_retryable_fallback():
    primary = StubProvider(
        diagnosis_outcome=ProviderRateLimitError("quota exhausted")
    )
    fallback = StubProvider(diagnosis_outcome=make_diagnosis())

    def failing_observer(_attempt: ProviderAttempt) -> None:
        raise RuntimeError("observer failure")

    router = ProviderRouter(
        make_registry(groq=primary, gemini=fallback),
        [
            enabled_config(ProviderId.GROQ, priority=0),
            enabled_config(ProviderId.GEMINI, priority=1),
        ],
        attempt_observer=failing_observer,
    )

    result = asyncio.run(
        router.generate_diagnosis(
            ProviderIncidentRequest.from_context(make_context())
        )
    )

    assert result == make_diagnosis()
    assert primary.diagnosis_calls == 1
    assert fallback.diagnosis_calls == 1
