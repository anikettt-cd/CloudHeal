import asyncio

import pytest
from pydantic import ValidationError

from cloudheal_ai.exceptions import (
    InvalidDiagnosisError,
    InvalidIncidentContextError,
    InvalidRemediationProposalError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ResourceTargetMismatchError,
)
from cloudheal_ai.diagnosis.context import IncidentContext, KubernetesEvidence
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.llm.providers.base import (
    LLMProvider,
    ProviderIncidentRequest,
    ProviderRemediationRequest,
)
from cloudheal_ai.orchestration.service import IncidentOrchestrator
from cloudheal_ai.orchestration.models import (
    IncidentOrchestrationStatus,
    IncidentOrchestrationResult,
)
from cloudheal_ai.planning.models import (
    EvidenceReference,
    RemediationProposal,
    RestartJustification,
)
from cloudheal_ai.planning.service import PlanningReasonCode, RemediationPlanner


RESOURCE_KEY = "kubernetes:deployment:default:api"


class FakeLLMProvider:
    def __init__(self, proposal_target: str = RESOURCE_KEY) -> None:
        self.calls = []
        self.diagnosis_requests = []
        self.remediation_requests = []
        self.proposal_target = proposal_target

    async def generate_diagnosis(self, request: ProviderIncidentRequest):
        self.calls.append("diagnosis")
        self.diagnosis_requests.append(request)
        return DiagnosisResult(
            summary="Deployment has unavailable replicas",
            suspected_root_cause="One or more pods are unhealthy",
            confidence=0.85,
            supporting_evidence=["ready_replicas: 0"],
        )

    async def generate_remediation(
        self,
        request: ProviderRemediationRequest,
    ):
        self.calls.append("remediation")
        self.remediation_requests.append(request)
        assert (
            request.diagnosis.summary
            == "Deployment has unavailable replicas"
        )

        return RemediationProposal(
            target_resource_key=self.proposal_target,
            action="RESTART_DEPLOYMENT",
            rationale="A restart may restore healthy replicas",
            confidence=0.7,
            expected_outcome="Deployment returns to a healthy state",
            safety_considerations=[
                "Human review is required.",
            ],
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


def make_context() -> IncidentContext:
    return IncidentContext(
        incident_id="incident-123",
        resource_key=RESOURCE_KEY,
        status="OPEN",
        classification="DEPLOYMENT_DEGRADED",
        evidence={
            "reasons": ["NO_READY_REPLICAS"],
            "desired_replicas": 3,
            "ready_replicas": 1,
            "available_replicas": 1,
        },
        kubernetes=KubernetesEvidence(
            deployment={
                "desired_replicas": 3,
                "ready_replicas": 1,
                "available_replicas": 1,
            }
        ),
    )


def test_orchestrator_runs_diagnosis_before_remediation():
    provider = FakeLLMProvider()
    orchestrator = IncidentOrchestrator(provider)

    result = asyncio.run(
        orchestrator.run(make_context())
    )

    assert provider.calls == ["diagnosis", "remediation"]
    assert result.status == IncidentOrchestrationStatus.DIAGNOSIS_AND_PROPOSAL
    assert isinstance(result.diagnosis, DiagnosisResult)
    assert isinstance(result.proposal, RemediationProposal)
    assert result.proposal.target_resource_key == RESOURCE_KEY


def test_provider_inputs_are_prepared_bounded_and_do_not_contain_context():
    context = make_context()
    context.evidence["password"] = "provider-secret-value"
    context.evidence["large_log"] = "x" * 100_000
    provider = FakeLLMProvider()

    result = asyncio.run(IncidentOrchestrator(provider).run(context))

    diagnosis_request = provider.diagnosis_requests[0]
    remediation_request = provider.remediation_requests[0]
    assert isinstance(diagnosis_request, ProviderIncidentRequest)
    assert isinstance(remediation_request, ProviderRemediationRequest)
    assert not hasattr(diagnosis_request, "context")
    assert not hasattr(remediation_request, "context")
    assert diagnosis_request.target_resource_key == RESOURCE_KEY
    assert remediation_request.target_resource_key == RESOURCE_KEY
    assert diagnosis_request.prepared_evidence.truncation.size_exceeded
    assert remediation_request.prepared_evidence.truncation.size_exceeded
    assert "provider-secret-value" not in diagnosis_request.evidence_json
    assert "provider-secret-value" not in remediation_request.evidence_json
    assert result.status == IncidentOrchestrationStatus.NO_ACTION


def test_run_rejects_mutated_invalid_incident_context():
    context = make_context()
    context.status = None
    provider = FakeLLMProvider()

    with pytest.raises(
        InvalidIncidentContextError,
        match="valid IncidentContext",
    ):
        asyncio.run(IncidentOrchestrator(provider).run(context))

    assert provider.calls == []


def test_evidence_preparation_failure_prevents_provider_call():
    context = make_context()
    context.evidence["unsupported"] = object()
    provider = FakeLLMProvider()

    with pytest.raises(
        InvalidIncidentContextError,
        match="evidence could not be safely prepared",
    ):
        asyncio.run(IncidentOrchestrator(provider).run(context))

    assert provider.calls == []


def test_orchestrator_rejects_mismatched_proposal_target():
    provider = FakeLLMProvider(
        proposal_target="kubernetes:deployment:default:another-api"
    )
    orchestrator = IncidentOrchestrator(provider)

    with pytest.raises(ResourceTargetMismatchError, match="target does not match"):
        asyncio.run(orchestrator.run(make_context()))

    assert provider.calls == ["diagnosis", "remediation"]


class InvalidDiagnosisProvider(FakeLLMProvider):
    async def generate_diagnosis(self, request: ProviderIncidentRequest):
        self.calls.append("diagnosis")
        return {"summary": "Unvalidated diagnosis"}


class InvalidRemediationProvider(FakeLLMProvider):
    async def generate_remediation(
        self,
        request: ProviderRemediationRequest,
    ):
        self.calls.append("remediation")
        return {"action": "RESTART_DEPLOYMENT"}


def test_orchestrator_rejects_invalid_diagnosis_type():
    provider = InvalidDiagnosisProvider()
    orchestrator = IncidentOrchestrator(provider)

    with pytest.raises(InvalidDiagnosisError, match="must return a DiagnosisResult"):
        asyncio.run(orchestrator.analyze_incident(make_context()))

    assert provider.calls == ["diagnosis"]


def test_orchestrator_rejects_invalid_remediation_type():
    provider = InvalidRemediationProvider()
    orchestrator = IncidentOrchestrator(provider)

    with pytest.raises(InvalidRemediationProposalError, match="must return a RemediationProposal"):
        asyncio.run(orchestrator.analyze_incident(make_context()))

    assert provider.calls == ["diagnosis", "remediation"]


def test_explicit_result_returns_no_action():
    provider = FakeLLMProvider()

    async def no_action(
        request: ProviderRemediationRequest,
    ):
        provider.calls.append("remediation")
        return RemediationProposal(
            target_resource_key=request.target_resource_key,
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
        async def generate_diagnosis(self, request: ProviderIncidentRequest):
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


def test_run_rejects_mutated_invalid_diagnosis_before_planning():
    class MutatedDiagnosisProvider(FakeLLMProvider):
        async def generate_diagnosis(self, request: ProviderIncidentRequest):
            diagnosis = await super().generate_diagnosis(request)
            diagnosis.confidence = 1.5
            return diagnosis

    provider = MutatedDiagnosisProvider()

    with pytest.raises(
        InvalidDiagnosisError,
        match="valid DiagnosisResult",
    ):
        asyncio.run(IncidentOrchestrator(provider).run(make_context()))

    assert provider.calls == ["diagnosis"]


def test_different_mock_provider_can_be_injected():
    class AlternativeProvider:
        async def generate_diagnosis(self, request: ProviderIncidentRequest):
            return DiagnosisResult(
                summary="Alternative diagnosis",
                suspected_root_cause="Unavailable evidence",
                confidence=0.45,
            )

        async def generate_remediation(
            self,
            request: ProviderRemediationRequest,
        ):
            raise AssertionError("planning should be skipped")

    provider = AlternativeProvider()
    assert isinstance(provider, LLMProvider)

    result = asyncio.run(IncidentOrchestrator(provider).run(make_context()))

    assert result.status == IncidentOrchestrationStatus.PLANNING_SKIPPED
    assert result.diagnosis.summary == "Alternative diagnosis"


def test_run_rejects_invalid_diagnosis_with_explicit_error():
    class InvalidProvider:
        async def generate_diagnosis(self, request: ProviderIncidentRequest):
            return {"summary": "invalid"}

        async def generate_remediation(
            self,
            request: ProviderRemediationRequest,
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
            request: ProviderRemediationRequest,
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
        async def generate_diagnosis(self, request: ProviderIncidentRequest):
            raise provider_error

        async def generate_remediation(
            self,
            request: ProviderRemediationRequest,
        ):
            raise AssertionError("planning should not be called")

    with pytest.raises(type(provider_error)):
        asyncio.run(IncidentOrchestrator(FailingProvider()).run(make_context()))


def test_unexpected_provider_exception_is_not_swallowed():
    class UnexpectedProvider:
        async def generate_diagnosis(self, request: ProviderIncidentRequest):
            raise RuntimeError("unexpected provider failure")

        async def generate_remediation(
            self,
            request: ProviderRemediationRequest,
        ):
            raise AssertionError("planning should not be called")

    with pytest.raises(RuntimeError, match="unexpected provider failure"):
        asyncio.run(IncidentOrchestrator(UnexpectedProvider()).run(make_context()))


def test_analyze_incident_uses_consolidated_workflow():
    provider = FakeLLMProvider()
    result = asyncio.run(
        IncidentOrchestrator(provider).analyze_incident(make_context())
    )

    assert isinstance(result, IncidentOrchestrationResult)
    assert result.status == IncidentOrchestrationStatus.DIAGNOSIS_AND_PROPOSAL
    assert provider.calls == ["diagnosis", "remediation"]


def test_run_rejects_mutated_invalid_proposal_model():
    class MutatedProposalProvider(FakeLLMProvider):
        async def generate_remediation(
            self,
            request: ProviderRemediationRequest,
        ):
            proposal = await super().generate_remediation(
                request,
            )
            proposal.safety_considerations = [""]
            return proposal

    provider = MutatedProposalProvider()

    with pytest.raises(
        InvalidRemediationProposalError,
        match="valid RemediationProposal",
    ):
        asyncio.run(IncidentOrchestrator(provider).run(make_context()))

    assert provider.calls == ["diagnosis", "remediation"]


def test_analyze_incident_reports_no_action():
    provider = FakeLLMProvider()

    async def no_action(
        request: ProviderRemediationRequest,
    ):
        provider.calls.append("remediation")
        return RemediationProposal(
            target_resource_key=request.target_resource_key,
            action=None,
            rationale="Additional evidence is required.",
            confidence=0.4,
            expected_outcome="Do not change the deployment.",
        )

    provider.generate_remediation = no_action
    result = asyncio.run(
        IncidentOrchestrator(provider).analyze_incident(make_context())
    )

    assert result.status == IncidentOrchestrationStatus.NO_ACTION
    assert result.proposal is not None
    assert result.proposal.action is None


def test_analyze_incident_reports_planning_skipped():
    class LowConfidenceProvider(FakeLLMProvider):
        async def generate_diagnosis(self, request: ProviderIncidentRequest):
            self.calls.append("diagnosis")
            return DiagnosisResult(
                summary="Insufficient evidence",
                suspected_root_cause="Unknown",
                confidence=0.3,
            )

    result = asyncio.run(
        IncidentOrchestrator(
            LowConfidenceProvider()
        ).analyze_incident(make_context())
    )

    assert result.status == IncidentOrchestrationStatus.PLANNING_SKIPPED
    assert result.proposal is None
    assert result.reason_code == "LOW_CONFIDENCE_DIAGNOSIS"


def test_orchestration_result_rejects_restart_under_no_action():
    diagnosis = DiagnosisResult(
        summary="Deployment degraded",
        suspected_root_cause="Pods are not ready",
        confidence=0.8,
    )
    proposal = RemediationProposal(
        target_resource_key=RESOURCE_KEY,
        action="RESTART_DEPLOYMENT",
        rationale="Restart the deployment.",
        confidence=0.7,
        expected_outcome="Replicas recover.",
        restart_justification="REPLICA_DEGRADATION",
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            )
        ],
    )

    with pytest.raises(ValidationError):
        IncidentOrchestrationResult(
            status=IncidentOrchestrationStatus.NO_ACTION,
            diagnosis=diagnosis,
            proposal=proposal,
            reason_code=PlanningReasonCode.NO_ACTION_RECOMMENDED,
        )


def test_orchestration_result_requires_restart_proposal():
    diagnosis = DiagnosisResult(
        summary="Deployment degraded",
        suspected_root_cause="Pods are not ready",
        confidence=0.8,
    )

    with pytest.raises(ValidationError):
        IncidentOrchestrationResult(
            status=IncidentOrchestrationStatus.DIAGNOSIS_AND_PROPOSAL,
            diagnosis=diagnosis,
            proposal=None,
            reason_code=PlanningReasonCode.RESTART_DEPLOYMENT_RECOMMENDED,
        )


def test_orchestration_planning_skipped_requires_reason():
    diagnosis = DiagnosisResult(
        summary="Insufficient evidence",
        suspected_root_cause="Unknown",
        confidence=0.3,
    )

    with pytest.raises(ValidationError):
        IncidentOrchestrationResult(
            status=IncidentOrchestrationStatus.PLANNING_SKIPPED,
            diagnosis=diagnosis,
            proposal=None,
            reason_code=PlanningReasonCode.NO_ACTION_RECOMMENDED,
        )


def test_orchestration_accepts_plain_string_reason_codes():
    diagnosis = DiagnosisResult(
        summary="Insufficient evidence",
        suspected_root_cause="Unknown",
        confidence=0.3,
    )
    skipped = IncidentOrchestrationResult(
        status=IncidentOrchestrationStatus.PLANNING_SKIPPED,
        diagnosis=diagnosis,
        proposal=None,
        reason_code="LOW_CONFIDENCE_DIAGNOSIS",
    )
    no_action = IncidentOrchestrationResult(
        status=IncidentOrchestrationStatus.NO_ACTION,
        diagnosis=diagnosis,
        proposal=None,
        reason_code="NO_ACTION_RECOMMENDED",
    )

    assert skipped.reason_code == "LOW_CONFIDENCE_DIAGNOSIS"
    assert no_action.reason_code == "NO_ACTION_RECOMMENDED"


def test_planner_revalidates_mutated_context_before_provider_call():
    context = make_context()
    context.status = None
    provider = FakeLLMProvider()
    diagnosis = DiagnosisResult(
        summary="Deployment degraded",
        suspected_root_cause="Pods are not ready",
        confidence=0.8,
    )

    with pytest.raises(InvalidIncidentContextError):
        asyncio.run(RemediationPlanner(provider).plan(context, diagnosis))

    assert provider.calls == []


def test_planner_revalidates_nonfinite_diagnosis_before_provider_call():
    context = make_context()
    diagnosis = DiagnosisResult(
        summary="Deployment degraded",
        suspected_root_cause="Pods are not ready",
        confidence=0.8,
    )
    diagnosis.confidence = float("nan")
    provider = FakeLLMProvider()

    with pytest.raises(InvalidDiagnosisError):
        asyncio.run(RemediationPlanner(provider).plan(context, diagnosis))

    assert provider.calls == []
