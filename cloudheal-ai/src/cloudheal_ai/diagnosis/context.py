from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class RecoveryAttemptContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_id: str
    action: str
    status: str
    reason_code: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    started_at: str | None = None
    updated_at: str | None = None
    finished_at: str | None = None


class KubernetesEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deployment: dict[str, Any] | None = None
    pods: list[dict[str, Any]] = Field(default_factory=list)
    events: list[dict[str, Any]] = Field(default_factory=list)
    partial: bool = False
    errors: dict[str, str] = Field(default_factory=dict)


class IncidentContext(BaseModel):
    """Read-only incident snapshot supplied to the AI diagnosis layer."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str | int
    resource_key: str
    status: str
    classification: str
    first_seen: str | None = None
    last_seen: str | None = None

    evidence: dict[str, Any] = Field(default_factory=dict)
    recovery_attempts: list[RecoveryAttemptContext] = Field(
        default_factory=list
    )
    kubernetes: KubernetesEvidence = Field(
        default_factory=KubernetesEvidence
    )
