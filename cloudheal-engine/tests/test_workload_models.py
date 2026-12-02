from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from cloudheal_engine.workloads.models import (
    DesiredState,
    WorkloadRecord,
    WorkloadState,
)


def make_workload(**overrides):
    data = {
        "name": "test-api",
        "image": "nginx:latest",
        "cpu_limit": 1.5,
        "memory_limit_mb": 512,
    }
    data.update(overrides)
    return WorkloadRecord(**data)


def test_generates_unique_workload_ids():
    first = make_workload()
    second = make_workload()

    assert isinstance(first.workload_id, UUID)
    assert isinstance(second.workload_id, UUID)
    assert first.workload_id != second.workload_id


def test_applies_default_states():
    workload = make_workload()

    assert workload.desired_state == DesiredState.RUNNING
    assert workload.actual_state == WorkloadState.PENDING


def test_accepts_all_declared_desired_states():
    assert DesiredState("RUNNING") is DesiredState.RUNNING
    assert DesiredState("STOPPED") is DesiredState.STOPPED


def test_accepts_all_declared_workload_states():
    for state in ("PENDING", "SCHEDULED", "RUNNING", "FAILED", "STOPPED"):
        assert WorkloadState(state).value == state


def test_node_id_is_optional():
    workload = make_workload()

    assert workload.node_id is None


def test_accepts_uuid_node_id():
    node_id = UUID("12345678-1234-5678-1234-567812345678")

    workload = make_workload(node_id=node_id)

    assert workload.node_id == node_id


def test_generates_timezone_aware_timestamps():
    workload = make_workload()

    assert isinstance(workload.created_at, datetime)
    assert isinstance(workload.updated_at, datetime)
    assert workload.created_at.tzinfo is not None
    assert workload.updated_at.tzinfo is not None
    assert workload.created_at.utcoffset().total_seconds() == 0
    assert workload.updated_at.utcoffset().total_seconds() == 0


def test_accepts_explicit_states_and_resource_limits():
    workload = make_workload(
        desired_state=DesiredState.STOPPED,
        actual_state=WorkloadState.FAILED,
        cpu_limit=2.0,
        memory_limit_mb=1024,
    )

    assert workload.desired_state is DesiredState.STOPPED
    assert workload.actual_state is WorkloadState.FAILED
    assert workload.cpu_limit == 2.0
    assert workload.memory_limit_mb == 1024


def test_rejects_invalid_desired_state():
    with pytest.raises(ValidationError):
        make_workload(desired_state="PAUSED")


def test_rejects_invalid_actual_state():
    with pytest.raises(ValidationError):
        make_workload(actual_state="UNKNOWN")


def test_rejects_invalid_workload_id():
    with pytest.raises(ValidationError):
        make_workload(workload_id="not-a-uuid")


def test_rejects_invalid_node_id():
    with pytest.raises(ValidationError):
        make_workload(node_id="not-a-uuid")


def test_assignment_validation_rejects_invalid_state():
    workload = make_workload()

    with pytest.raises(ValidationError):
        workload.actual_state = "UNKNOWN"


def test_assignment_validation_accepts_valid_state():
    workload = make_workload()

    workload.actual_state = WorkloadState.RUNNING

    assert workload.actual_state is WorkloadState.RUNNING


def test_assignment_validation_rejects_invalid_cpu_type():
    workload = make_workload()

    with pytest.raises(ValidationError):
        workload.cpu_limit = "not-a-number"


def test_accepts_explicit_timestamps():
    timestamp = datetime(2026, 12, 3, tzinfo=UTC)

    workload = make_workload(
        created_at=timestamp,
        updated_at=timestamp,
    )

    assert workload.created_at == timestamp
    assert workload.updated_at == timestamp
