import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from cloudheal_control_plane import database
from cloudheal_control_plane import database_admin as admin


def _create_unversioned_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        for statement in admin._BASELINE_STATEMENTS:
            connection.execute(statement)
        connection.commit()
    finally:
        connection.close()


def _add_representative_records(path: Path) -> dict:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(
        """
        INSERT INTO workloads VALUES (
            'workload-1', 'api', 'example/api:1', 'RUNNING',
            'RUNNING', 'node-1', 1.5, 512, 'created', 'updated'
        )
        """
    )
    connection.execute(
        """
        INSERT INTO nodes (
            node_id, hostname, address, status, last_seen,
            system_info, runtime_info
        ) VALUES ('node-1', 'host', '127.0.0.1', 'READY', 'seen', '{}', '{}')
        """
    )
    connection.execute(
        """
        INSERT INTO events (
            event_type, workload_id, node_id, details, created_at
        ) VALUES ('RECOVERY', 'workload-1', 'node-1',
                  '{"execution_id":"exec-1"}', 'event-time')
        """
    )
    connection.execute(
        """
        INSERT INTO incidents (
            resource_key, status, classification, first_seen, last_seen,
            resolved_at, evidence
        ) VALUES ('deployment/default/api', 'OPEN', 'UNAVAILABLE',
                  'first', 'last', NULL, '{"source":"test"}')
        """
    )
    incident_id = connection.execute(
        "SELECT incident_id FROM incidents"
    ).fetchone()[0]
    connection.execute(
        """
        INSERT INTO incidents (
            resource_key, status, classification, first_seen, last_seen,
            resolved_at, evidence
        ) VALUES ('deployment/default/worker', 'OPEN', 'UNAVAILABLE',
                  'first', 'last', NULL, '{"source":"test"}')
        """
    )
    second_incident_id = connection.execute(
        "SELECT MAX(incident_id) FROM incidents"
    ).fetchone()[0]
    recovery_rows = [
        (
            second_incident_id,
            "RESTART_DEPLOYMENT",
            "IN_PROGRESS",
            "manual",
            '{"execution_id":"exec-in-progress","attempt":2}',
            "started-in-progress",
            "updated-in-progress",
            None,
        ),
        (
            incident_id,
            "SCALE_DEPLOYMENT",
            "UNKNOWN",
            "timeout",
            '{"execution_id":"exec-unknown","result":"uncertain"}',
            "started-unknown",
            "updated-unknown",
            None,
        ),
    ]
    connection.executemany(
        """
        INSERT INTO recovery_attempts (
            incident_id, action, status, reason_code, details,
            started_at, updated_at, finished_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        recovery_rows,
    )
    connection.commit()
    connection.close()
    return {
        "incident_id": incident_id,
        "second_incident_id": second_incident_id,
        "recovery_rows": recovery_rows,
    }


def _recovery_records(path: Path) -> list[tuple]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            """
            SELECT incident_id, action, status, reason_code, details,
                   started_at, updated_at, finished_at
            FROM recovery_attempts ORDER BY attempt_id
            """
        ).fetchall()
    finally:
        connection.close()


def _database_snapshot(path: Path) -> dict[str, list[tuple]]:
    primary_keys = {
        "workloads": "workload_id",
        "nodes": "node_id",
        "events": "event_id",
        "incidents": "incident_id",
        "recovery_attempts": "attempt_id",
    }
    connection = sqlite3.connect(path)
    try:
        return {
            table: connection.execute(
                f'SELECT * FROM "{table}" ORDER BY "{primary_keys[table]}"'
            ).fetchall()
            for table in admin.TABLE_NAMES
        }
    finally:
        connection.close()


def _add_operator_resolution(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            """
            UPDATE incidents
            SET status = 'RESOLVED', resolved_at = 'operator-confirmed'
            WHERE incident_id = 1
            """
        )
        connection.execute(
            """
            UPDATE recovery_attempts
            SET status = 'SUCCEEDED',
                details = '{"operator_resolution":"confirmed"}',
                finished_at = 'operator-finished'
            WHERE attempt_id = 1
            """
        )
        connection.commit()
    finally:
        connection.close()


def _fail_post_replacement_verification(
    monkeypatch,
    destination: Path,
) -> None:
    inspect = admin._inspect_backup_file

    def fail_destination(path: Path) -> dict:
        result = inspect(path)
        if Path(path) == destination.resolve():
            raise admin.DatabaseAdminError("injected post-replacement failure")
        return result

    monkeypatch.setattr(admin, "_inspect_backup_file", fail_destination)


def test_fresh_migration_and_repeated_initialization(tmp_path):
    path = tmp_path / "fresh.db"

    admin.initialize_database(path)
    first_schema = sqlite3.connect(path)
    first_objects = first_schema.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    first_schema.close()

    admin.initialize_database(path)

    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )] == sorted(admin.TABLE_NAMES)
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall() == first_objects
    finally:
        connection.close()


def test_existing_unversioned_schema_is_stamped_without_data_loss(tmp_path):
    path = tmp_path / "legacy.db"
    _create_unversioned_database(path)
    expected = _add_representative_records(path)
    before = _recovery_records(path)

    admin.initialize_database(path)

    assert _recovery_records(path) == before == expected["recovery_rows"]
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM workloads").fetchone()[0] == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()


def test_startup_validation_does_not_migrate_empty_database(tmp_path):
    path = tmp_path / "not-migrated.db"
    sqlite3.connect(path).close()

    with pytest.raises(admin.DatabaseAdminError, match="cloudheal-db migrate"):
        admin.verify_database(path)

    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert admin._is_empty_database(connection)
    finally:
        connection.close()


def test_incompatible_unversioned_database_is_rejected_without_data_loss(
    tmp_path,
):
    path = tmp_path / "incomplete.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE workloads (workload_id TEXT)")
    connection.execute(
        "INSERT INTO workloads VALUES ('preserve-me')"
    )
    connection.commit()
    connection.close()

    with pytest.raises(admin.DatabaseAdminError, match="not the supported"):
        admin.initialize_database(path)

    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert connection.execute(
            "SELECT workload_id FROM workloads"
        ).fetchone()[0] == "preserve-me"
    finally:
        connection.close()


def test_unversioned_database_rejects_extra_schema_and_changed_partial_index(
    tmp_path,
):
    with_extra_view = tmp_path / "extra-view.db"
    _create_unversioned_database(with_extra_view)
    connection = sqlite3.connect(with_extra_view)
    connection.execute("CREATE VIEW unexpected_view AS SELECT 1 AS value")
    connection.commit()
    connection.close()
    with pytest.raises(admin.DatabaseAdminError, match="unexpected objects"):
        admin.initialize_database(with_extra_view)

    changed_index = tmp_path / "changed-index.db"
    connection = sqlite3.connect(changed_index)
    for statement in admin._BASELINE_STATEMENTS:
        connection.execute(
            statement.replace("status = 'OPEN'", "status = 'CLOSED'")
        )
    connection.commit()
    connection.close()
    with pytest.raises(admin.DatabaseAdminError, match="incompatible definitions"):
        admin.initialize_database(changed_index)


def test_baseline_preserves_partial_unique_indexes_and_foreign_key(tmp_path):
    path = tmp_path / "legacy-constraints.db"
    _create_unversioned_database(path)

    admin.initialize_database(path)

    connection = sqlite3.connect(path)
    try:
        indexes = {
            row[1]: (row[2], row[4])
            for row in connection.execute(
                "PRAGMA index_list('incidents')"
            )
        }
        recovery_indexes = {
            row[1]: (row[2], row[4])
            for row in connection.execute(
                "PRAGMA index_list('recovery_attempts')"
            )
        }
        assert indexes["idx_one_open_incident_per_resource"] == (1, 1)
        assert recovery_indexes["idx_one_active_recovery_per_incident"] == (
            1,
            1,
        )
        fk = connection.execute(
            "PRAGMA foreign_key_list('recovery_attempts')"
        ).fetchone()
        assert (fk[2], fk[3], fk[4]) == (
            "incidents",
            "incident_id",
            "incident_id",
        )
        connection.execute(
            """
            INSERT INTO incidents (
                resource_key, status, classification, first_seen, last_seen
            ) VALUES ('same', 'OPEN', 'x', 'a', 'a')
            """
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO incidents (
                    resource_key, status, classification, first_seen, last_seen
                ) VALUES ('same', 'OPEN', 'x', 'b', 'b')
                """
            )
    finally:
        connection.close()


def test_unsupported_future_schema_version_is_rejected(tmp_path):
    path = tmp_path / "future.db"
    admin.initialize_database(path)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 999")
    connection.commit()
    connection.close()

    with pytest.raises(admin.DatabaseAdminError, match="newer than supported"):
        admin.initialize_database(path)
    with pytest.raises(admin.DatabaseAdminError, match="newer than supported"):
        admin.verify_database(path)


def test_failed_migration_rolls_back_schema_and_user_version(tmp_path, monkeypatch):
    path = tmp_path / "rollback.db"
    monkeypatch.setattr(
        admin,
        "_BASELINE_STATEMENTS",
        (*admin._BASELINE_STATEMENTS, "CREATE TABLE invalid ("),
    )

    with pytest.raises(admin.DatabaseAdminError, match="migration failed"):
        admin.initialize_database(path)

    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall() == []
    finally:
        connection.close()


def test_future_registered_migrations_run_in_order(tmp_path, monkeypatch):
    path = tmp_path / "future-step.db"
    admin.initialize_database(path)
    applied = []

    def migration_two(connection):
        applied.append(2)
        connection.execute("CREATE TABLE migration_marker (value TEXT)")

    def validate_two(connection):
        expected = admin._baseline_schema()
        actual = {
            f"{object_type}:{name}": admin._normalized_sql(sql)
            for object_type, name, sql in connection.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE type IN ('table', 'index') "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert all(actual.get(key) == value for key, value in expected.items())
        assert connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'migration_marker'"
        ).fetchone()

    monkeypatch.setattr(admin, "LATEST_SCHEMA_VERSION", 2)
    monkeypatch.setattr(
        admin,
        "MIGRATIONS",
        {1: admin._apply_baseline, 2: migration_two},
    )
    monkeypatch.setattr(
        admin,
        "SCHEMA_VALIDATORS",
        {1: admin._validate_baseline_schema, 2: validate_two},
    )

    admin.initialize_database(path)

    assert applied == [2]
    assert admin.get_schema_version(path) == 2
    admin.verify_database(path)


def test_concurrent_migration_attempts_are_serialized(tmp_path):
    path = tmp_path / "concurrent.db"

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _: admin.initialize_database(path), range(6)))

    assert admin.get_schema_version(path) == 1
    admin.verify_database(path)


def test_existing_test_fixture_path_remains_supported(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "fixture.db")

    database.initialize_database()

    assert admin.get_schema_version(database.DB_PATH) == 1


def test_wal_backup_manifest_and_unresolved_recoveries_are_preserved(tmp_path):
    source = tmp_path / "source.db"
    admin.initialize_database(source)
    expected = _add_representative_records(source)
    source_snapshot = _database_snapshot(source)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    connection = sqlite3.connect(source)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        connection.close()
    backup, manifest_path = admin.create_backup(
        source,
        tmp_path / "nested" / "portable.db",
    )

    result = admin.validate_backup(backup, manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert result["integrity_check"] == "ok"
    assert result["foreign_key_check"] == {"result": "ok", "violations": 0}
    assert result["tables"] == {
        "workloads": 1,
        "nodes": 1,
        "events": 1,
        "incidents": 2,
        "recovery_attempts": 2,
    }
    assert manifest["backup_format_version"] == 1
    assert manifest["schema_version"] == 1
    assert manifest["tables"] == result["tables"]
    assert manifest["sha256"] == hashlib.sha256(backup.read_bytes()).hexdigest()
    assert manifest["backup_size_bytes"] == backup.stat().st_size
    assert manifest["integrity_check"] == "ok"
    assert manifest["foreign_key_check"] == {"result": "ok", "violations": 0}
    assert set(manifest) == {
        "backup_format_version",
        "schema_version",
        "created_at_utc",
        "sqlite_version",
        "application_version",
        "tables",
        "integrity_check",
        "foreign_key_check",
        "backup_size_bytes",
        "sha256",
    }
    assert _recovery_records(backup) == expected["recovery_rows"]
    assert _database_snapshot(backup) == source_snapshot
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash


def test_backup_refuses_source_path_and_existing_destination(tmp_path):
    source = tmp_path / "source.db"
    admin.initialize_database(source)

    with pytest.raises(admin.DatabaseAdminError, match="cannot be the source"):
        admin.create_backup(source, source)

    destination = tmp_path / "exists.db"
    destination.write_bytes(b"keep")
    with pytest.raises(admin.DatabaseAdminError, match="already exists"):
        admin.create_backup(source, destination)
    assert destination.read_bytes() == b"keep"


def test_restore_to_fresh_destination_and_preserves_backup(tmp_path):
    source = tmp_path / "source.db"
    admin.initialize_database(source)
    _add_representative_records(source)
    backup, manifest_path = admin.create_backup(source, tmp_path / "backup.db")
    backup_hash = hashlib.sha256(backup.read_bytes()).hexdigest()
    destination = tmp_path / "restored" / "cloudheal.db"
    destination.parent.mkdir()
    Path(str(destination) + "-wal").write_bytes(b"stale WAL")
    Path(str(destination) + "-shm").write_bytes(b"stale SHM")

    restored = admin.restore_backup(
        backup,
        destination,
        manifest_path=manifest_path,
    )

    assert restored == destination
    assert _database_snapshot(destination) == _database_snapshot(backup)
    assert not Path(str(destination) + "-wal").exists()
    assert not Path(str(destination) + "-shm").exists()
    assert admin.validate_backup(destination)["tables"] == admin.validate_backup(
        backup,
        manifest_path,
    )["tables"]
    assert _recovery_records(destination) == _recovery_records(backup)
    connection = sqlite3.connect(destination)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == backup_hash


def test_restore_refuses_existing_destination_unless_overwrite_is_explicit(
    tmp_path,
):
    source = tmp_path / "source.db"
    admin.initialize_database(source)
    _add_representative_records(source)
    backup, _ = admin.create_backup(source, tmp_path / "backup.db")
    destination = tmp_path / "destination.db"
    connection = sqlite3.connect(destination)
    connection.execute("CREATE TABLE keep_me (value TEXT)")
    connection.execute("INSERT INTO keep_me VALUES ('old')")
    connection.commit()
    connection.close()

    with pytest.raises(admin.DatabaseAdminError, match="--overwrite"):
        admin.restore_backup(backup, destination)

    admin.restore_backup(backup, destination, overwrite=True)
    assert _recovery_records(destination) == _recovery_records(backup)
    assert list(tmp_path.glob(".cloudheal-rollback-*.db")) == []


def test_failed_post_replacement_verification_restores_original_destination(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "source.db"
    destination = tmp_path / "destination.db"
    admin.initialize_database(source)
    admin.initialize_database(destination)
    _add_representative_records(source)
    _add_representative_records(destination)
    _add_operator_resolution(destination)
    original = _database_snapshot(destination)
    backup, manifest = admin.create_backup(source, tmp_path / "backup.db")
    backup_hash = hashlib.sha256(backup.read_bytes()).hexdigest()
    manifest_hash = hashlib.sha256(manifest.read_bytes()).hexdigest()
    _fail_post_replacement_verification(monkeypatch, destination)

    with pytest.raises(
        admin.DatabaseAdminError,
        match="original destination was restored",
    ):
        admin.restore_backup(
            backup,
            destination,
            manifest_path=manifest,
            overwrite=True,
        )

    assert _database_snapshot(destination) == original
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == backup_hash
    assert hashlib.sha256(manifest.read_bytes()).hexdigest() == manifest_hash
    assert list(tmp_path.glob(".cloudheal-rollback-*.db")) == []


def test_failed_restore_of_new_destination_removes_incomplete_database(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "source.db"
    destination = tmp_path / "new-destination.db"
    admin.initialize_database(source)
    _add_representative_records(source)
    backup, _ = admin.create_backup(source, tmp_path / "backup.db")
    _fail_post_replacement_verification(monkeypatch, destination)

    with pytest.raises(
        admin.DatabaseAdminError,
        match="incomplete destination was removed",
    ):
        admin.restore_backup(backup, destination)

    assert not destination.exists()
    assert not Path(str(destination) + "-wal").exists()
    assert not Path(str(destination) + "-shm").exists()


def test_rollback_failure_preserves_snapshot_and_reports_critical_error(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "source.db"
    destination = tmp_path / "destination.db"
    admin.initialize_database(source)
    admin.initialize_database(destination)
    _add_representative_records(source)
    _add_representative_records(destination)
    _add_operator_resolution(destination)
    original = _database_snapshot(destination)
    backup, _ = admin.create_backup(source, tmp_path / "backup.db")
    _fail_post_replacement_verification(monkeypatch, destination)

    def fail_rollback(*args, **kwargs):
        raise OSError("injected rollback failure")

    monkeypatch.setattr(admin, "_restore_rollback_snapshot", fail_rollback)
    with pytest.raises(admin.DatabaseAdminError, match="CRITICAL"):
        admin.restore_backup(backup, destination, overwrite=True)

    snapshots = list(tmp_path.glob(".cloudheal-rollback-*.db"))
    assert len(snapshots) == 1
    assert _database_snapshot(snapshots[0]) == original


def test_failed_restore_preserves_committed_wal_destination_data(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "source.db"
    destination = tmp_path / "wal-destination.db"
    admin.initialize_database(source)
    admin.initialize_database(destination)
    _add_representative_records(source)
    _add_representative_records(destination)
    open_connection = sqlite3.connect(destination)
    open_connection.execute(
        """
        UPDATE incidents
        SET status = 'RESOLVED', resolved_at = 'committed-in-wal'
        WHERE incident_id = 1
        """
    )
    open_connection.commit()
    wal_path = Path(str(destination) + "-wal")
    assert wal_path.exists() and wal_path.stat().st_size > 0
    original = _database_snapshot(destination)
    backup, _ = admin.create_backup(source, tmp_path / "backup.db")
    _fail_post_replacement_verification(monkeypatch, destination)

    try:
        with pytest.raises(
            admin.DatabaseAdminError,
            match="original destination was restored",
        ):
            admin.restore_backup(backup, destination, overwrite=True)
    finally:
        open_connection.close()

    assert _database_snapshot(destination) == original


def test_restore_refuses_active_destination_database(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    destination = tmp_path / "destination.db"
    admin.initialize_database(source)
    admin.initialize_database(destination)
    backup, _ = admin.create_backup(source, tmp_path / "backup.db")

    monkeypatch.setattr(database, "DB_PATH", destination)
    lock_fd = database.acquire_database_usage_lock()
    try:
        with pytest.raises(admin.DatabaseAdminError, match="in use by CloudHeal"):
            admin.restore_backup(backup, destination, overwrite=True)
    finally:
        database.release_database_usage_lock(lock_fd)


def test_corrupt_backup_and_manifest_mismatch_are_rejected(tmp_path):
    source = tmp_path / "source.db"
    admin.initialize_database(source)
    backup, manifest_path = admin.create_backup(source, tmp_path / "backup.db")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(admin.DatabaseAdminError, match="SHA-256"):
        admin.validate_backup(backup, manifest_path)

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not an sqlite database")
    with pytest.raises(admin.DatabaseAdminError):
        admin.validate_backup(corrupt)


def test_invalid_manifest_is_rejected_and_safe_information_is_whitelisted(
    tmp_path,
):
    source = tmp_path / "source.db"
    admin.initialize_database(source)
    backup, manifest_path = admin.create_backup(source, tmp_path / "backup.db")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["unexpected_secret"] = "must-not-be-printed"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    displayed = admin.show_manifest(backup, manifest_path)
    assert "unexpected_secret" not in displayed
    with pytest.raises(admin.DatabaseAdminError, match="unexpected fields"):
        admin.validate_backup(backup, manifest_path)

    manifest.pop("unexpected_secret")
    manifest["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(admin.DatabaseAdminError, match="SHA-256"):
        admin.validate_backup(backup, manifest_path)

    manifest_path.write_text("{", encoding="utf-8")
    with pytest.raises(admin.DatabaseAdminError, match="invalid"):
        admin.validate_backup(backup, manifest_path)


def test_unversioned_database_can_be_backed_up_without_migration(tmp_path):
    source = tmp_path / "legacy.db"
    _create_unversioned_database(source)
    _add_representative_records(source)
    before_version = admin.get_schema_version(source)
    backup, manifest_path = admin.create_backup(source, tmp_path / "legacy-copy.db")

    assert before_version == 0
    assert admin.validate_backup(backup, manifest_path)["schema_version"] == 0
    assert admin.get_schema_version(source) == 0
