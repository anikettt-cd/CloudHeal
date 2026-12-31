import json
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    field_validator,
    model_validator,
)

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.evidence import (
    DEFAULT_MAX_ITEMS,
    DEFAULT_MAX_SERIALIZED_BYTES,
    PreparedEvidence,
    prepare_evidence,
    validate_prepared_evidence_bounds,
    validate_evidence_input_complexity,
)
from cloudheal_ai.diagnosis.models import DiagnosisResult


MAX_PROVIDER_REQUEST_BYTES = 64 * 1024


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _payload_size(value: Any) -> int:
    return len(_canonical_json(value).encode("utf-8"))


class ProviderIncidentRequest(BaseModel):
    """Immutable provider input containing only bounded prepared evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_resource_key: StrictStr = Field(min_length=1)
    evidence_json: StrictStr = Field(min_length=2)

    @field_validator("target_resource_key")
    @classmethod
    def require_nonblank_target(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("target_resource_key must not be blank")
        return value

    @field_validator("evidence_json")
    @classmethod
    def require_bounded_prepared_evidence(cls, value: str) -> str:
        if len(value.encode("utf-8")) > DEFAULT_MAX_SERIALIZED_BYTES:
            raise ValueError("Provider evidence exceeds the byte limit")
        evidence = PreparedEvidence.model_validate_json(value)
        validate_prepared_evidence_bounds(evidence)
        if value != _canonical_json(evidence.model_dump(mode="json")):
            raise ValueError("Provider evidence must use canonical JSON")
        return value

    @model_validator(mode="after")
    def validate_provider_boundary(self):
        if (
            self.prepared_evidence.metadata.get("resource_key")
            != self.target_resource_key
        ):
            raise ValueError(
                "Provider request target must match prepared evidence"
            )
        if _payload_size(self.to_payload()) > MAX_PROVIDER_REQUEST_BYTES:
            raise ValueError("Provider request exceeds the byte limit")
        if _payload_size(self.model_dump(mode="json")) > MAX_PROVIDER_REQUEST_BYTES:
            raise ValueError("Provider request exceeds the byte limit")
        return self

    @property
    def prepared_evidence(self) -> PreparedEvidence:
        return PreparedEvidence.model_validate_json(self.evidence_json)

    def to_payload(self) -> dict[str, Any]:
        return {
            "target_resource_key": self.target_resource_key,
            "evidence": self.prepared_evidence.model_dump(mode="json"),
        }

    @classmethod
    def from_prepared_evidence(
        cls,
        target_resource_key: str,
        evidence: PreparedEvidence,
    ) -> "ProviderIncidentRequest":
        if not isinstance(evidence, PreparedEvidence):
            raise TypeError("evidence must be PreparedEvidence")
        validate_prepared_evidence_bounds(evidence)
        return cls(
            target_resource_key=target_resource_key,
            evidence_json=_canonical_json(evidence.model_dump(mode="json")),
        )

    @classmethod
    def from_context(
        cls,
        context: IncidentContext,
    ) -> "ProviderIncidentRequest":
        if not isinstance(context, IncidentContext):
            raise TypeError("context must be an IncidentContext")
        validate_evidence_input_complexity(context)
        context = IncidentContext.model_validate(
            context.model_dump(mode="python")
        )
        prepared = prepare_evidence(context)
        return cls.from_prepared_evidence(context.resource_key, prepared)


class ProviderRemediationRequest(ProviderIncidentRequest):
    """Provider input for advisory planning, with no raw incident context."""

    diagnosis_json: StrictStr = Field(min_length=2)

    @field_validator("diagnosis_json")
    @classmethod
    def require_valid_diagnosis(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_PROVIDER_REQUEST_BYTES:
            raise ValueError("Provider diagnosis exceeds the byte limit")
        diagnosis = DiagnosisResult.model_validate_json(value)
        if value != _canonical_json(diagnosis.model_dump(mode="json")):
            raise ValueError("Provider diagnosis must use canonical JSON")
        return value

    @model_validator(mode="after")
    def validate_remediation_request_size(self):
        if _payload_size(self.to_payload()) > MAX_PROVIDER_REQUEST_BYTES:
            raise ValueError("Provider request exceeds the byte limit")
        if _payload_size(self.model_dump(mode="json")) > MAX_PROVIDER_REQUEST_BYTES:
            raise ValueError("Provider request exceeds the byte limit")
        return self

    @property
    def diagnosis(self) -> DiagnosisResult:
        return DiagnosisResult.model_validate_json(self.diagnosis_json)

    def to_payload(self) -> dict[str, Any]:
        return {
            **super().to_payload(),
            "diagnosis": self.diagnosis.model_dump(mode="json"),
        }

    @classmethod
    def from_context(
        cls,
        context: IncidentContext,
        diagnosis: DiagnosisResult,
        evidence: PreparedEvidence | None = None,
    ) -> "ProviderRemediationRequest":
        if not isinstance(context, IncidentContext):
            raise TypeError("context must be an IncidentContext")
        if not isinstance(diagnosis, DiagnosisResult):
            raise TypeError("diagnosis must be a DiagnosisResult")
        validate_evidence_input_complexity(context)
        context = IncidentContext.model_validate(
            context.model_dump(mode="python")
        )
        validated_diagnosis = DiagnosisResult.model_validate(
            diagnosis.model_dump(mode="python")
        )
        prepared = (
            evidence
            if evidence is not None
            else prepare_evidence(context)
        )
        validate_prepared_evidence_bounds(prepared)
        prepared_incident_id = prepared.metadata.get("incident_id")
        if (
            type(prepared_incident_id) is not type(context.incident_id)
            or prepared_incident_id != context.incident_id
            or prepared.metadata.get("resource_key") != context.resource_key
        ):
            raise ValueError(
                "Prepared evidence identity does not match incident context"
            )
        return cls(
            target_resource_key=context.resource_key,
            evidence_json=_canonical_json(prepared.model_dump(mode="json")),
            diagnosis_json=_canonical_json(
                validated_diagnosis.model_dump(mode="json")
            ),
        )
