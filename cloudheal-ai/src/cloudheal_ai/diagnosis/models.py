from pydantic import BaseModel, ConfigDict, Field, field_validator


class DiagnosisResult(BaseModel):
    """Structured, non-authoritative diagnosis produced by the AI."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    suspected_root_cause: str = Field(min_length=1)
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        allow_inf_nan=False,
    )

    contributing_factors: list[str] = Field(default_factory=list)
    supporting_evidence: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)

    requires_human_review: bool = True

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

    @field_validator("summary", "suspected_root_cause")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Text fields must not be empty or whitespace")
        return value

    @field_validator(
        "contributing_factors",
        "supporting_evidence",
        "missing_information",
    )
    @classmethod
    def reject_blank_list_entries(cls, value: list[str]) -> list[str]:
        for entry in value:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError(
                    "List entries must be non-empty strings"
                )
        return value

    @field_validator("requires_human_review", mode="before")
    @classmethod
    def require_human_review(cls, value: object) -> bool:
        if not isinstance(value, bool):
            raise ValueError(
                "requires_human_review must be an actual boolean"
            )
        if not value:
            raise ValueError(
                "Diagnosis results must require human review"
            )
        return value
