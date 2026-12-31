import os
import stat
import uuid
from pathlib import Path

from cloudheal_node_agent import identity


def test_get_node_id_persists_value(tmp_path, monkeypatch):
    identity_file = tmp_path / "node_id"
    monkeypatch.setattr(identity, "IDENTITY_FILE", identity_file)

    first = identity.get_node_id()
    second = identity.get_node_id()

    assert first == second
    assert identity_file.read_text(encoding="utf-8").strip() == first
    # Validate UUID format
    uuid.UUID(first)


def test_get_node_id_reads_existing_value(tmp_path, monkeypatch):
    identity_file = tmp_path / "node_id"
    expected = "existing-node-id"
    identity_file.parent.mkdir(parents=True, exist_ok=True)
    identity_file.write_text(expected, encoding="utf-8")
    monkeypatch.setattr(identity, "IDENTITY_FILE", identity_file)

    assert identity.get_node_id() == expected


def test_empty_identity_file_is_replaced(tmp_path, monkeypatch):
    identity_file = tmp_path / "node_id"
    identity_file.parent.mkdir(parents=True, exist_ok=True)
    identity_file.write_text("  ", encoding="utf-8")
    monkeypatch.setattr(identity, "IDENTITY_FILE", identity_file)

    node_id = identity.get_node_id()

    uuid.UUID(node_id)
    assert identity_file.read_text(encoding="utf-8").strip() == node_id


def test_persisted_identity_has_restricted_posix_permissions(
    tmp_path,
    monkeypatch,
):
    if os.name != "posix":
        return
    identity_file = tmp_path / "cloudheal" / "node_id"
    monkeypatch.setattr(identity, "IDENTITY_FILE", identity_file)

    identity.get_node_id()

    assert stat.S_IMODE(identity_file.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(identity_file.stat().st_mode) == 0o600
