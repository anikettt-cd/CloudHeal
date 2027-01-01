import asyncio
import threading
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.exceptions import (
    ProviderConfigurationError,
    ProviderError,
    ProviderTimeoutError,
)
from cloudheal_ai.llm.providers.base import (
    ProviderIncidentRequest,
    ProviderRemediationRequest,
)
from cloudheal_ai.llm.providers.config import ProviderConfig, ProviderId
from cloudheal_ai.llm.providers.registry import ProviderRegistry
from cloudheal_ai.llm.providers.router import ProviderRouter
from cloudheal_ai.orchestration.models import IncidentOrchestrationStatus
from cloudheal_ai.orchestration.service import IncidentOrchestrator
from cloudheal_ai.planning.models import (
    EvidenceReference,
    RemediationProposal,
    RestartJustification,
)

from cloudheal_control_plane import database
from cloudheal_control_plane.api import app
from cloudheal_control_plane.infrastructure import incident_advisor
from cloudheal_control_plane.infrastructure.incident_advisor import (
    IncidentAdvisor,
    IncidentNotFoundError,
    ai_advisory_enabled,
    build_incident_context,
    create_incident_advisor,
)
from auth_helpers import api_headers


RESOURCE_KEY = "kubernetes:deployment:apps:web"


def _snapshot(**updates):
    value = {
        "deployment": {
            "name": "web",
            "namespace": "apps",
            "uid": "deployment-uid",
            "generation": 8,
            "observed_generation": 8,
            "desired_replicas": 3,
            "replicas": 3,
            "ready_replicas": 1,
            "available_replicas": 1,
            "updated_replicas": 3,
            "conditions": [],
        },
        "pods": [],
        "events": [],
        "partial": False,
        "errors": {},
        "deployment_unchanged_during_collection": True,
        "event_selection": {
            "candidate_count": 0,
            "included_count": 0,
            "omitted_relevant_count": 0,
            "ambiguous_count": 0,
        },
    }
    value.update(updates)
    return value


def _incident(evidence=None):
    result = database.observe_incident(
        resource_key=RESOURCE_KEY,
        classification="DEPLOYMENT_DEGRADED",
        evidence=evidence
        or {
            "desired_replicas": 3,
            "ready_replicas": 1,
            "available_replicas": 1,
        },
        observed_at="2027-01-01T00:00:00+00:00",
    )
    return result["incident_id"]


def _proposal(request):
    return RemediationProposal(
        target_resource_key=request.target_resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="The fresh Deployment snapshot shows degraded replicas.",
        confidence=0.8,
        expected_outcome="The Deployment may return to its desired replica count.",
        safety_considerations=["Human review remains mandatory."],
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
            EvidenceReference(
                source="kubernetes.deployment",
                key="available_replicas",
            ),
        ],
    )


class StaticProvider:
    def __init__(self):
        self.calls = []

    async def generate_diagnosis(self, request: ProviderIncidentRequest):
        self.calls.append("diagnosis")
        return DiagnosisResult(
            summary="The Deployment has fewer ready replicas than desired.",
            suspected_root_cause="One or more workload Pods are not ready.",
            confidence=0.9,
            supporting_evidence=["ready_replicas is below desired_replicas"],
        )

    async def generate_remediation(
        self,
        request: ProviderRemediationRequest,
    ):
        self.calls.append("remediation")
        return _proposal(request)


def _prepare_context(monkeypatch, *, incident_evidence=None, snapshot=None):
    incident_id = _incident(incident_evidence)
    snapshots = []
    selected_snapshot = snapshot or _snapshot()

    def get_snapshot(namespace, name):
        snapshots.append((namespace, name))
        return selected_snapshot

    monkeypatch.setattr(
        incident_advisor,
        "get_deployment_advisory_evidence",
        get_snapshot,
    )
    return incident_id, snapshots


def test_context_assembles_one_incident_and_compact_recovery_history(
    monkeypatch,
):
    incident_id = _incident()
    claim = database.claim_recovery_attempt(
        incident_id,
        "RESTART_DEPLOYMENT",
        details={"api_key": "must-not-be-sent-to-advice"},
    )
    database.finish_recovery_attempt(
        claim["attempt_id"],
        "FAILED",
        reason_code="ROLLOUT_FAILED",
        details={"secret": "must-not-be-sent-to-advice"},
    )
    calls = []
    monkeypatch.setattr(
        incident_advisor,
        "get_deployment_advisory_evidence",
        lambda namespace, name: calls.append((namespace, name))
        or _snapshot(),
    )

    context = build_incident_context(incident_id)

    assert calls == [("apps", "web")]
    assert context.incident_id == incident_id
    assert context.resource_key == RESOURCE_KEY
    assert context.recovery_attempts[0].status == "FAILED"
    assert context.recovery_attempts[0].reason_code == "ROLLOUT_FAILED"
    assert context.recovery_attempts[0].details == {}
    assert context.kubernetes.deployment["uid"] == "deployment-uid"
    assert "must-not-be-sent-to-advice" not in repr(context.model_dump())
    assert context.evidence["advisory_collection"]["kubernetes_partial"] is False
    assert context.evidence["advisory_collection"][
        "deployment_unchanged_during_collection"
    ] is True


def test_context_rejects_missing_incident_and_unexpected_resource_target(
    monkeypatch,
):
    with pytest.raises(IncidentNotFoundError):
        build_incident_context(404)

    incident_id = _incident()
    with patch.object(
        incident_advisor,
        "get_incident_for_advice",
        return_value={
            "incident_id": incident_id,
            "resource_key": "kubernetes:pod:apps:web",
        },
    ):
        with pytest.raises(ValueError):
            build_incident_context(incident_id)


def test_advisory_pipeline_preserves_contradiction_refusal(monkeypatch):
    incident_id, _ = _prepare_context(
        monkeypatch,
        incident_evidence={
            "desired_replicas": 3,
            "ready_replicas": 2,
            "available_replicas": 2,
        },
    )
    provider = StaticProvider()
    advisor = IncidentAdvisor(IncidentOrchestrator(provider), ())

    result = asyncio.run(advisor.advise(incident_id))

    assert result["advisory"]["status"] == IncidentOrchestrationStatus.NO_ACTION
    assert result["advisory"]["reason_code"] == "CONTRADICTORY_EVIDENCE"
    assert result["evidence"]["contradiction_count"] > 0
    assert result["evidence"]["partial_collection"] is False
    assert result["evidence"]["deployment_unchanged_during_collection"] is True


def test_advisory_pipeline_preserves_truncation_and_partial_metadata(
    monkeypatch,
):
    incident_id, _ = _prepare_context(
        monkeypatch,
        incident_evidence={
            "large_observation": "x" * 34_000,
            "desired_replicas": 3,
            "ready_replicas": 1,
            "available_replicas": 1,
        },
    )
    advisor = IncidentAdvisor(IncidentOrchestrator(StaticProvider()), ())

    result = asyncio.run(advisor.advise(incident_id))

    assert result["evidence"]["truncation"]["size_exceeded"] is True
    assert result["advisory"]["status"] == IncidentOrchestrationStatus.NO_ACTION
    assert result["advisory"]["reason_code"] == "TRUNCATED_EVIDENCE"

    database.resolve_incident(
        RESOURCE_KEY,
        "2027-01-01T00:01:00+00:00",
    )
    partial_id, _ = _prepare_context(
        monkeypatch,
        snapshot={
            **_snapshot(),
            "partial": True,
            "errors": {"events": "Workload events could not be collected"},
        },
    )
    partial_result = asyncio.run(advisor.advise(partial_id))
    assert partial_result["evidence"]["partial_collection"] is True
    assert partial_result["evidence"]["collection_errors"] == {
        "events": "Workload events could not be collected"
    }
    assert partial_result["advisory"]["status"] == IncidentOrchestrationStatus.NO_ACTION
    assert partial_result["advisory"]["reason_code"] == "PARTIAL_EVIDENCE"


class FallbackProvider(StaticProvider):
    def __init__(self, fail=False):
        super().__init__()
        self.fail = fail

    async def generate_diagnosis(self, request):
        if self.fail:
            self.calls.append("diagnosis")
            raise ProviderTimeoutError("provider timeout")
        return await super().generate_diagnosis(request)

    async def generate_remediation(self, request):
        if self.fail:
            self.calls.append("remediation")
            raise ProviderTimeoutError("provider timeout")
        return await super().generate_remediation(request)


def test_advisory_uses_existing_provider_router_fallback(monkeypatch):
    incident_id, _ = _prepare_context(monkeypatch)
    first = FallbackProvider(fail=True)
    second = FallbackProvider()
    registry = ProviderRegistry()
    registry.register(ProviderId.GROQ, first)
    registry.register(ProviderId.GEMINI, second)
    configs = [
        ProviderConfig(
            provider_id=ProviderId.GROQ,
            model_name="test-groq",
            api_key=SecretStr("test-groq-key"),
            priority=0,
        ),
        ProviderConfig(
            provider_id=ProviderId.GEMINI,
            model_name="test-gemini",
            api_key=SecretStr("test-gemini-key"),
            priority=1,
        ),
    ]
    advisor = IncidentAdvisor(
        IncidentOrchestrator(ProviderRouter(registry, configs)),
        (),
    )

    result = asyncio.run(advisor.advise(incident_id))

    assert result["advisory"]["status"] == (
        IncidentOrchestrationStatus.DIAGNOSIS_AND_PROPOSAL
    )
    assert first.calls == ["diagnosis", "remediation"]
    assert second.calls == ["diagnosis", "remediation"]


def test_ai_advisory_feature_flag_defaults_off_and_rejects_invalid_values(
    monkeypatch,
):
    monkeypatch.delenv("CLOUDHEAL_AI_ENABLED", raising=False)
    assert ai_advisory_enabled() is False
    monkeypatch.setenv("CLOUDHEAL_AI_ENABLED", "true")
    assert ai_advisory_enabled() is True
    monkeypatch.setenv("CLOUDHEAL_AI_ENABLED", "sometimes")
    with pytest.raises(ProviderConfigurationError):
        ai_advisory_enabled()


def test_ai_provider_clients_are_closed_by_advisor_factory(monkeypatch):
    closed = []

    class Client(StaticProvider):
        def __init__(self, provider_id):
            super().__init__()
            self.provider_id = provider_id

        async def aclose(self):
            closed.append(self.provider_id)

    monkeypatch.setenv("GROQ_ENABLED", "true")
    monkeypatch.setenv("GROQ_API_KEY", "not-a-real-key")
    monkeypatch.setenv("GROQ_MODEL", "test-groq")
    monkeypatch.setenv("GEMINI_ENABLED", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-gemini")
    monkeypatch.setattr(
        incident_advisor,
        "GroqProvider",
        lambda config: Client(ProviderId.GROQ),
    )
    monkeypatch.setattr(
        incident_advisor,
        "GeminiProvider",
        lambda config: Client(ProviderId.GEMINI),
    )

    advisor = asyncio.run(create_incident_advisor())
    asyncio.run(advisor.aclose())

    assert closed == [ProviderId.GROQ, ProviderId.GEMINI]


class FakeAdvisor:
    def __init__(self, error=None):
        self.error = error
        self.closed = False

    async def advise(self, incident_id):
        if self.error is not None:
            raise self.error
        return {"incident_id": incident_id, "advisory": {"status": "NO_ACTION"}}

    async def aclose(self):
        self.closed = True


def test_advice_route_is_admin_only_and_disabled_by_default():
    with TestClient(app) as client:
        disabled = client.post(
            "/incidents/1/advice",
            headers=api_headers(),
        )
        viewer = client.post(
            "/incidents/1/advice",
            headers=api_headers("viewer"),
        )
        unauthenticated = client.post("/incidents/1/advice")

    assert disabled.status_code == 503
    assert viewer.status_code == 403
    assert unauthenticated.status_code == 401


def test_advisor_initialization_failure_keeps_control_plane_running(
    monkeypatch,
    caplog,
):
    monitor_started = threading.Event()
    reconciliation_started = threading.Event()

    async def failing_advisor_factory():
        raise ProviderConfigurationError("sensitive provider config detail")

    async def monitor_loop():
        monitor_started.set()
        await asyncio.Future()

    async def reconciliation_loop():
        reconciliation_started.set()
        await asyncio.Future()

    monkeypatch.setattr(
        "cloudheal_control_plane.api.ai_advisory_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "cloudheal_control_plane.api.create_incident_advisor",
        failing_advisor_factory,
    )
    monkeypatch.setattr(
        "cloudheal_control_plane.api.incident_monitor_loop",
        monitor_loop,
    )
    monkeypatch.setattr(
        "cloudheal_control_plane.api._recovery_reconciliation_loop",
        reconciliation_loop,
    )

    with TestClient(app) as client:
        assert monitor_started.wait(timeout=2)
        assert reconciliation_started.wait(timeout=2)
        assert app.state.incident_advisor is None
        response = client.post(
            "/incidents/42/advice",
            headers=api_headers(),
        )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "AI advisory is disabled or unavailable"
    }
    assert "ProviderConfigurationError" in caplog.text
    assert "sensitive provider config detail" not in caplog.text


def test_advice_route_never_calls_recovery_and_closes_provider_lifecycle(
    monkeypatch,
):
    advisor = FakeAdvisor()
    monkeypatch.setattr(
        "cloudheal_control_plane.api.ai_advisory_enabled",
        lambda: True,
    )

    async def create_advisor():
        return advisor

    monkeypatch.setattr(
        "cloudheal_control_plane.api.create_incident_advisor",
        create_advisor,
    )
    with patch("cloudheal_control_plane.api.execute_recovery") as executor:
        with TestClient(app) as client:
            response = client.post(
                "/incidents/42/advice",
                headers=api_headers(),
            )

    assert response.status_code == 200
    assert response.json() == {
        "incident_id": 42,
        "advisory": {"status": "NO_ACTION"},
    }
    assert advisor.closed is True
    executor.assert_not_called()


def test_advice_route_sanitizes_provider_failures(monkeypatch):
    advisor = FakeAdvisor(ProviderError("api_key=provider-secret-value"))
    monkeypatch.setattr(
        "cloudheal_control_plane.api.ai_advisory_enabled",
        lambda: True,
    )

    async def create_advisor():
        return advisor

    monkeypatch.setattr(
        "cloudheal_control_plane.api.create_incident_advisor",
        create_advisor,
    )
    with TestClient(app) as client:
        response = client.post(
            "/incidents/42/advice",
            headers=api_headers(),
        )

    assert response.status_code == 502
    assert response.json() == {"detail": "AI provider request failed"}
    assert "provider-secret-value" not in response.text
