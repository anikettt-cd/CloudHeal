from pydantic import BaseModel, Field

from cloudheal_engine.workloads.models import (
    DesiredState,
    WorkloadRecord,
    WorkloadState,
)


class WorkloadCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    image: str = Field(min_length=1, max_length=255)

    desired_state: DesiredState = DesiredState.RUNNING

    cpu_limit: float = Field(default=1.0, gt=0)
    memory_limit_mb: int = Field(default=256, gt=0)
