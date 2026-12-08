from pydantic import BaseModel, ConfigDict, Field


class DiagnosisResult(BaseModel):
    """Structured, non-authoritative diagnosis produced by the AI."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    suspected_root_cause: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)

    contributing_factors: list[str] = Field(default_factory=list)
    supporting_evidence: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)

    requires_human_review: bool = True
