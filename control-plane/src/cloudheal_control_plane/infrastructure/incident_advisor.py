"""Explicit, read-only AI advice for persisted Kubernetes incidents."""

from __future__ import annotations

import asyncio
import os

from cloudheal_ai.diagnosis.context import (
    IncidentContext,
    KubernetesEvidence,
    RecoveryAttemptContext,
)
from cloudheal_ai.diagnosis.evidence import prepare_evidence
from cloudheal_ai.exceptions import ProviderConfigurationError
from cloudheal_ai.llm.providers.config import ProviderConfig, ProviderId
from cloudheal_ai.llm.providers.gemini import GeminiProvider
from cloudheal_ai.llm.providers.groq import GroqProvider
from cloudheal_ai.llm.providers.registry import ProviderRegistry
from cloudheal_ai.llm.providers.router import ProviderRouter
from cloudheal_ai.orchestration.service import IncidentOrchestrator

from cloudheal_control_plane.database import get_incident_for_advice
from cloudheal_control_plane.infrastructure.async_utils import (
    run_blocking_to_completion,
)
from cloudheal_control_plane.providers.kubernetes.adapter import (
    get_deployment_advisory_evidence,
)
from cloudheal_control_plane.providers.kubernetes.validation import validate_name


_SUPPORTED_PROVIDER_IDS = (ProviderId.GROQ, ProviderId.GEMINI)


class IncidentNotFoundError(Exception):
    """Raised when the requested persisted incident does not exist."""


class IncidentAdvisor:
    def __init__(
        self,
        orchestrator: IncidentOrchestrator,
        providers: tuple[GroqProvider | GeminiProvider, ...],
    ) -> None:
        self._orchestrator = orchestrator
        self._providers = providers

    async def advise(self, incident_id: int) -> dict:
        context = await run_blocking_to_completion(
            build_incident_context,
            incident_id,
        )
        prepared = prepare_evidence(context)
        result = await self._orchestrator.run(context)
        collection = context.evidence["advisory_collection"]
        return {
            "incident_id": context.incident_id,
            "advisory": result.model_dump(mode="json"),
            "evidence": {
                "partial_collection": context.kubernetes.partial,
                "collection_errors": context.kubernetes.errors,
                "event_selection": collection["event_selection"],
                "deployment_unchanged_during_collection": collection[
                    "deployment_unchanged_during_collection"
                ],
                "truncation": prepared.truncation.model_dump(mode="json"),
                "contradiction_count": len(prepared.contradictions),
            },
        }

    async def aclose(self) -> None:
        outcomes = await asyncio.gather(
            *(provider.aclose() for provider in self._providers),
            return_exceptions=True,
        )
        if any(isinstance(outcome, BaseException) for outcome in outcomes):
            raise RuntimeError("One or more AI provider clients failed to close")


def ai_advisory_enabled() -> bool:
    raw_value = os.environ.get("CLOUDHEAL_AI_ENABLED", "false").strip().lower()
    if raw_value in {"1", "true", "yes", "on"}:
        return True
    if raw_value in {"0", "false", "no", "off", ""}:
        return False
    raise ProviderConfigurationError("Invalid AI advisory enablement setting")


def _incident_target(resource_key: str) -> tuple[str, str]:
    parts = resource_key.split(":", 3)
    if len(parts) != 4 or parts[:2] != ["kubernetes", "deployment"]:
        raise ValueError("Incident does not identify a Kubernetes Deployment")
    namespace = validate_name(parts[2], "namespace", namespace=True)
    name = validate_name(parts[3], "name")
    return namespace, name


def build_incident_context(incident_id: int) -> IncidentContext:
    incident = get_incident_for_advice(incident_id)
    if incident is None:
        raise IncidentNotFoundError

    namespace, deployment_name = _incident_target(incident["resource_key"])
    snapshot = get_deployment_advisory_evidence(
        namespace=namespace,
        name=deployment_name,
    )
    evidence = dict(incident["evidence"])
    evidence["advisory_collection"] = {
        "event_selection": snapshot["event_selection"],
        "deployment_unchanged_during_collection": snapshot[
            "deployment_unchanged_during_collection"
        ],
        "kubernetes_partial": snapshot["partial"],
    }

    recovery_attempts = [
        RecoveryAttemptContext(
            attempt_id=str(attempt["attempt_id"]),
            action=attempt["action"],
            status=attempt["status"],
            reason_code=attempt["reason_code"],
            started_at=attempt["started_at"],
            updated_at=attempt["updated_at"],
            finished_at=attempt["finished_at"],
        )
        for attempt in incident["recovery_attempts"]
    ]
    return IncidentContext(
        incident_id=incident["incident_id"],
        resource_key=incident["resource_key"],
        status=incident["status"],
        classification=incident["classification"],
        first_seen=incident["first_seen"],
        last_seen=incident["last_seen"],
        evidence=evidence,
        recovery_attempts=recovery_attempts,
        kubernetes=KubernetesEvidence(
            deployment=snapshot["deployment"],
            pods=snapshot["pods"],
            events=snapshot["events"],
            partial=snapshot["partial"],
            errors=snapshot["errors"],
        ),
    )


async def create_incident_advisor() -> IncidentAdvisor:
    configurations = tuple(
        ProviderConfig.from_environment(provider_id)
        for provider_id in _SUPPORTED_PROVIDER_IDS
    )
    registry = ProviderRegistry()
    providers: list[GroqProvider | GeminiProvider] = []
    provider_types = {
        ProviderId.GROQ: GroqProvider,
        ProviderId.GEMINI: GeminiProvider,
    }

    try:
        for configuration in configurations:
            if not configuration.enabled:
                continue
            provider = provider_types[configuration.provider_id](configuration)
            registry.register(configuration.provider_id, provider)
            providers.append(provider)

        if not providers:
            raise ProviderConfigurationError(
                "AI advisory is enabled but no supported provider is configured"
            )
        router = ProviderRouter(registry, configurations)
        return IncidentAdvisor(
            IncidentOrchestrator(router),
            tuple(providers),
        )
    except Exception:
        if providers:
            await asyncio.gather(
                *(provider.aclose() for provider in providers),
                return_exceptions=True,
            )
        raise
