from enum import StrEnum
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class RestartJustification(StrEnum):
    REPLICA_DEGRADATION = "REPLICA_DEGRADATION"
    CRASH_LOOP = "CRASH_LOOP"


class EvidenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal[
        "context.evidence",
        "kubernetes.deployment",
        "kubernetes.pods",
        "kubernetes.events",
    ]
    index: int | None = None
    key: str = Field(min_length=1)

    @field_validator("index", mode="before")
    @classmethod
    def reject_boolean_and_negative_indexes(
        cls,
        value: object,
    ) -> object:
        if value is None:
            return value
        if isinstance(value, bool):
            raise ValueError("Evidence index must be a non-negative integer")
        if not isinstance(value, int):
            raise ValueError("Evidence index must be an integer")
        if value < 0:
            raise ValueError("Evidence index must be non-negative")
        return value

    @field_validator("key")
    @classmethod
    def reject_blank_key(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Evidence key must not be blank")
        return value

    @model_validator(mode="after")
    def validate_source_index_combination(self):
        indexed_sources = {
            "kubernetes.pods",
            "kubernetes.events",
        }
        if self.source in indexed_sources:
            if not isinstance(self.index, int):
                raise ValueError(
                    "Pods and events evidence references require an index"
                )
        else:
            if self.index is not None:
                raise ValueError(
                    "Context and Deployment evidence references "
                    "must not have an index"
                )
        return self


class RemediationProposal(BaseModel):
    """Non-authoritative remediation recommendation produced by the AI."""

    model_config = ConfigDict(extra="forbid")

    target_resource_key: str = Field(min_length=1)
    action: Literal["RESTART_DEPLOYMENT"] | None

    rationale: str = Field(min_length=1)
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        allow_inf_nan=False,
    )
    expected_outcome: str = Field(min_length=1)

    safety_considerations: list[str] = Field(default_factory=list)
    requires_human_review: bool = True
    restart_justification: RestartJustification | None = None
    evidence_references: list[EvidenceReference] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def validate_restart_contract(self):
        if self.action is None:
            if (
                self.restart_justification is not None
                or self.evidence_references
            ):
                raise ValueError(
                    "NO_ACTION proposals must not contain restart justification "
                    "or evidence references"
                )
        if self.action == "RESTART_DEPLOYMENT":
            if self.restart_justification is None:
                raise ValueError(
                    "Restart proposals require a restart justification"
                )
            if not self.evidence_references:
                raise ValueError(
                    "Restart proposals require evidence references"
                )
        return self

    @field_validator(
        "rationale",
        "expected_outcome",
    )
    @classmethod
    def require_non_blank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError(
                "Proposal text fields must not be blank"
            )
        return value

    @field_validator("safety_considerations")
    @classmethod
    def require_non_blank_safety_considerations(
        cls,
        value: list[str],
    ) -> list[str]:
        for entry in value:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError(
                    "Safety considerations must be nonblank strings"
                )
        return value

    @field_validator("confidence", mode="before")
    @classmethod
    def reject_boolean_confidence(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Confidence must be a number, not a boolean")
        if isinstance(value, str):
            raise ValueError(
                "Confidence must be a number, not a numeric string"
            )
        return value

    @field_validator("requires_human_review", mode="before")
    @classmethod
    def require_human_review(cls, value: object) -> bool:
        if not isinstance(value, bool):
            raise ValueError(
                "requires_human_review must be an actual boolean"
            )
        if value is not True:
            raise ValueError(
                "Remediation proposals must require human review"
            )
        return value

    @field_validator("target_resource_key")
    @classmethod
    def require_non_blank_target(cls, value: str) -> str:
        if not value.strip():
            raise ValueError(
                "target_resource_key must not be blank"
            )
        return value
