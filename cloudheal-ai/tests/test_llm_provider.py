import asyncio

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.llm.providers.base import LLMProvider
from cloudheal_ai.planning.models import (
    EvidenceReference,
    RemediationProposal,
    RestartJustification,
)


class FakeLLMProvider:
    async def generate_diagnosis(
        self,
        context: IncidentContext,
    ) -> DiagnosisResult:
        return DiagnosisResult(
            summary="Deployment has unavailable replicas.",
            suspected_root_cause="Pods are not becoming ready.",
            confidence=0.85,
        )

    async def generate_remediation(
        self,
        context: IncidentContext,
        diagnosis: DiagnosisResult,
    ) -> RemediationProposal:
        return RemediationProposal(
            target_resource_key=context.resource_key,
            action="RESTART_DEPLOYMENT",
            rationale=diagnosis.suspected_root_cause,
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

    diagnosis = await provider.generate_diagnosis(context)
    proposal = await provider.generate_remediation(context, diagnosis)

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
