import asyncio

import pytest

from cloudheal_ai.exceptions import (
    InvalidDiagnosisError,
    InvalidRemediationProposalError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ResourceTargetMismatchError,
)
from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.llm.providers.base import LLMProvider
from cloudheal_ai.orchestration.service import IncidentOrchestrator
from cloudheal_ai.orchestration.models import (
    IncidentOrchestrationStatus,
)
from cloudheal_ai.planning.models import RemediationProposal


RESOURCE_KEY = "kubernetes:deployment:default:api"


class FakeLLMProvider:
    def __init__(self, proposal_target: str = RESOURCE_KEY) -> None:
        self.calls = []
        self.proposal_target = proposal_target

    async def generate_diagnosis(self, context: IncidentContext):
        self.calls.append("diagnosis")
        return DiagnosisResult(
            summary="Deployment has unavailable replicas",
            suspected_root_cause="One or more pods are unhealthy",
            confidence=0.85,
            supporting_evidence=["ready_replicas: 0"],
        )

    async def generate_remediation(
        self,
        context: IncidentContext,
        diagnosis: DiagnosisResult,
    ):
        self.calls.append("remediation")
        assert diagnosis.summary == "Deployment has unavailable replicas"

        return RemediationProposal(
            target_resource_key=self.proposal_target,
            action="RESTART_DEPLOYMENT",
            rationale="A restart may restore healthy replicas",
            confidence=0.7,
            expected_outcome="Deployment returns to a healthy state",
        )


def make_context() -> IncidentContext:
    return IncidentContext(
        incident_id="incident-123",
        resource_key=RESOURCE_KEY,
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"reasons": ["NO_READY_REPLICAS"]},
    )


def test_orchestrator_runs_diagnosis_before_remediation():
    provider = FakeLLMProvider()
    orchestrator = IncidentOrchestrator(provider)

    diagnosis, proposal = asyncio.run(
        orchestrator.analyze_incident(make_context())
    )

    assert provider.calls == ["diagnosis", "remediation"]
    assert isinstance(diagnosis, DiagnosisResult)
    assert isinstance(proposal, RemediationProposal)
    assert proposal.target_resource_key == RESOURCE_KEY


def test_orchestrator_rejects_mismatched_proposal_target():
    provider = FakeLLMProvider(
        proposal_target="kubernetes:deployment:default:another-api"
    )
    orchestrator = IncidentOrchestrator(provider)

    with pytest.raises(ValueError, match="target does not match"):
        asyncio.run(orchestrator.analyze_incident(make_context()))

    assert provider.calls == ["diagnosis", "remediation"]


class InvalidDiagnosisProvider(FakeLLMProvider):
    async def generate_diagnosis(self, context: IncidentContext):
        self.calls.append("diagnosis")
        return {"summary": "Unvalidated diagnosis"}


class InvalidRemediationProvider(FakeLLMProvider):
    async def generate_remediation(
        self,
        context: IncidentContext,
        diagnosis: DiagnosisResult,
    ):
        self.calls.append("remediation")
        return {"action": "RESTART_DEPLOYMENT"}


def test_orchestrator_rejects_invalid_diagnosis_type():
    provider = InvalidDiagnosisProvider()
    orchestrator = IncidentOrchestrator(provider)

    with pytest.raises(TypeError, match="must return a DiagnosisResult"):
        asyncio.run(orchestrator.analyze_incident(make_context()))

    assert provider.calls == ["diagnosis"]


def test_orchestrator_rejects_invalid_remediation_type():
    provider = InvalidRemediationProvider()
    orchestrator = IncidentOrchestrator(provider)

    with pytest.raises(TypeError, match="must return a RemediationProposal"):
        asyncio.run(orchestrator.analyze_incident(make_context()))

    assert provider.calls == ["diagnosis", "remediation"]


def test_explicit_result_returns_no_action():
    provider = FakeLLMProvider()

    async def no_action(
        context: IncidentContext,
        diagnosis: DiagnosisResult,
    ):
        provider.calls.append("remediation")
        return RemediationProposal(
            target_resource_key=context.resource_key,
            action=None,
            rationale="Additional evidence is needed",
            confidence=0.4,
            expected_outcome="Collect additional evidence",
        )

    provider.generate_remediation = no_action
    result = asyncio.run(IncidentOrchestrator(provider).run(make_context()))

    assert result.status == IncidentOrchestrationStatus.NO_ACTION
    assert result.proposal is not None
    assert result.proposal.action is None
    assert result.reason_code == "NO_ACTION_RECOMMENDED"


def test_explicit_result_skips_planning_for_low_confidence():
    class LowConfidenceProvider(FakeLLMProvider):
        async def generate_diagnosis(self, context: IncidentContext):
            self.calls.append("diagnosis")
            return DiagnosisResult(
                summary="Insufficient evidence",
                suspected_root_cause="Unknown",
                confidence=0.3,
                missing_information=["Pod logs"],
            )

    provider = LowConfidenceProvider()
    result = asyncio.run(IncidentOrchestrator(provider).run(make_context()))

    assert result.status == IncidentOrchestrationStatus.PLANNING_SKIPPED
    assert result.proposal is None
    assert result.reason_code == "LOW_CONFIDENCE_DIAGNOSIS"
    assert provider.calls == ["diagnosis"]


def test_different_mock_provider_can_be_injected():
    class AlternativeProvider:
        async def generate_diagnosis(self, context: IncidentContext):
            return DiagnosisResult(
                summary="Alternative diagnosis",
                suspected_root_cause="Unavailable evidence",
                confidence=0.45,
            )

        async def generate_remediation(
            self,
            context: IncidentContext,
            diagnosis: DiagnosisResult,
        ):
            raise AssertionError("planning should be skipped")

    provider = AlternativeProvider()
    assert isinstance(provider, LLMProvider)

    result = asyncio.run(IncidentOrchestrator(provider).run(make_context()))

    assert result.status == IncidentOrchestrationStatus.PLANNING_SKIPPED
    assert result.diagnosis.summary == "Alternative diagnosis"


def test_run_rejects_invalid_diagnosis_with_explicit_error():
    class InvalidProvider:
        async def generate_diagnosis(self, context: IncidentContext):
            return {"summary": "invalid"}

        async def generate_remediation(
            self,
            context: IncidentContext,
            diagnosis: DiagnosisResult,
        ):
            raise AssertionError("planning should not be called")

    with pytest.raises(
        InvalidDiagnosisError,
        match="must return a DiagnosisResult",
    ):
        asyncio.run(IncidentOrchestrator(InvalidProvider()).run(make_context()))


def test_run_rejects_invalid_proposal_with_explicit_error():
    class InvalidProvider(FakeLLMProvider):
        async def generate_remediation(
            self,
            context: IncidentContext,
            diagnosis: DiagnosisResult,
        ):
            return {"action": "RESTART_DEPLOYMENT"}

    with pytest.raises(
        InvalidRemediationProposalError,
        match="must return a RemediationProposal",
    ):
        asyncio.run(IncidentOrchestrator(InvalidProvider()).run(make_context()))


def test_run_rejects_mismatched_target_with_explicit_error():
    provider = FakeLLMProvider(
        proposal_target="kubernetes:deployment:default:another-api"
    )

    with pytest.raises(ResourceTargetMismatchError, match="target does not match"):
        asyncio.run(IncidentOrchestrator(provider).run(make_context()))


@pytest.mark.parametrize(
    "provider_error",
    [
        ProviderTimeoutError("provider timed out"),
        ProviderUnavailableError("provider unavailable"),
    ],
)
def test_provider_failures_remain_distinguishable(provider_error):
    class FailingProvider:
        async def generate_diagnosis(self, context: IncidentContext):
            raise provider_error

        async def generate_remediation(
            self,
            context: IncidentContext,
            diagnosis: DiagnosisResult,
        ):
            raise AssertionError("planning should not be called")

    with pytest.raises(type(provider_error)):
        asyncio.run(IncidentOrchestrator(FailingProvider()).run(make_context()))


def test_unexpected_provider_exception_is_not_swallowed():
    class UnexpectedProvider:
        async def generate_diagnosis(self, context: IncidentContext):
            raise RuntimeError("unexpected provider failure")

        async def generate_remediation(
            self,
            context: IncidentContext,
            diagnosis: DiagnosisResult,
        ):
            raise AssertionError("planning should not be called")

    with pytest.raises(RuntimeError, match="unexpected provider failure"):
        asyncio.run(IncidentOrchestrator(UnexpectedProvider()).run(make_context()))
