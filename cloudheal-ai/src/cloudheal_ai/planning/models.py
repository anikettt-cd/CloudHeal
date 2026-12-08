from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RemediationProposal(BaseModel):
    """Non-authoritative remediation recommendation produced by the AI."""

    model_config = ConfigDict(extra="forbid")

    target_resource_key: str = Field(min_length=1)
    action: Literal["RESTART_DEPLOYMENT"] | None

    rationale: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    expected_outcome: str = Field(min_length=1)

    safety_considerations: list[str] = Field(default_factory=list)
    requires_human_review: bool = True
