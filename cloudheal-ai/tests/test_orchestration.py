import asyncio

import pytest

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.orchestration.service import IncidentOrchestrator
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
