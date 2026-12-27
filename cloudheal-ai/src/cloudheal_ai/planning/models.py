from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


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

    @field_validator("confidence", mode="before")
    @classmethod
    def reject_boolean_confidence(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Confidence must be a number, not a boolean")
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
