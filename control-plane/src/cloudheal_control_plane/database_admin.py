import argparse
import errno
import hashlib
import importlib.metadata
import json
import os
import sqlite3
import stat
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
import shutil
from typing import Callable, Iterator

import fcntl


BACKUP_FORMAT_VERSION = 1
LATEST_SCHEMA_VERSION = 1
TABLE_NAMES = (
    "workloads",
    "nodes",
    "events",
    "incidents",
    "recovery_attempts",
)

_BASELINE_STATEMENTS = (
    """
    CREATE TABLE workloads (
        workload_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        image TEXT NOT NULL,
        desired_state TEXT NOT NULL,
        actual_state TEXT NOT NULL,
        node_id TEXT,
        cpu_limit REAL NOT NULL,
        memory_limit_mb INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE nodes (
        node_id TEXT PRIMARY KEY,
        hostname TEXT NOT NULL,
        address TEXT NOT NULL,
        status TEXT NOT NULL,
        last_seen TEXT,
        system_info TEXT NOT NULL DEFAULT '{}',
        runtime_info TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL,
        workload_id TEXT,
        node_id TEXT,
        details TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE incidents (
        incident_id INTEGER PRIMARY KEY AUTOINCREMENT,
        resource_key TEXT NOT NULL,
        status TEXT NOT NULL,
        classification TEXT NOT NULL,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        resolved_at TEXT,
        evidence TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE UNIQUE INDEX idx_one_open_incident_per_resource
    ON incidents(resource_key)
    WHERE status = 'OPEN'
    """,
    """
    CREATE TABLE recovery_attempts (
        attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
        incident_id INTEGER NOT NULL,
        action TEXT NOT NULL,
        status TEXT NOT NULL,
        reason_code TEXT,
        details TEXT NOT NULL DEFAULT '{}',
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        finished_at TEXT,
        FOREIGN KEY (incident_id) REFERENCES incidents(incident_id)
    )
    """,
    """
    CREATE UNIQUE INDEX idx_one_active_recovery_per_incident
    ON recovery_attempts(incident_id)
    WHERE status IN ('IN_PROGRESS', 'UNKNOWN')
    """,
)


class DatabaseAdminError(RuntimeError):
    """A safe, operator-facing database administration error."""


def acquire_database_lock(
    database_path: Path,
    *,
    exclusive: bool,
    blocking: bool = True,
) -> int:
    database_path = Path(database_path)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = database_path.with_name(database_path.name + ".lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    lock_fd = os.open(lock_path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
        os.close(lock_fd)
        raise DatabaseAdminError("Database lock path is not a regular file")
    operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    if not blocking:
        operation |= fcntl.LOCK_NB
    try:
        fcntl.flock(lock_fd, operation)
    except OSError:
        os.close(lock_fd)
        raise
    return lock_fd


def release_database_lock(lock_fd: int) -> None:
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


@contextmanager
def _database_lock(
    database_path: Path,
    *,
    exclusive: bool,
    blocking: bool = True,
) -> Iterator[None]:
    try:
        lock_fd = acquire_database_lock(
            database_path,
            exclusive=exclusive,
            blocking=blocking,
        )
    except BlockingIOError as exc:
        raise DatabaseAdminError(
            "The destination database is in use by CloudHeal"
        ) from exc
    try:
        yield
    finally:
        release_database_lock(lock_fd)


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=10.0, isolation_level=None)
    connection.execute("PRAGMA busy_timeout = 10000")
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _readonly_connection(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise DatabaseAdminError(f"Database file does not exist: {path}")
    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=10.0,
        )
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection
    except sqlite3.Error as exc:
        raise DatabaseAdminError("Could not open the SQLite database") from exc


def _schema_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _is_empty_database(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type IN ('table', 'index', 'trigger', 'view')
          AND name NOT LIKE 'sqlite_%'
        LIMIT 1
        """
    ).fetchone()
    return row is None


def _normalized_sql(sql: str | None) -> str:
    return " ".join((sql or "").split())


def _baseline_schema() -> dict[str, str]:
    expected = sqlite3.connect(":memory:")
    try:
        for statement in _BASELINE_STATEMENTS:
            expected.execute(statement)
        rows = expected.execute(
            """
            SELECT type, name, sql FROM sqlite_master
            WHERE type IN ('table', 'index', 'trigger', 'view')
              AND name NOT LIKE 'sqlite_%'
            ORDER BY type, name
            """
        ).fetchall()
        return {
            f"{object_type}:{name}": _normalized_sql(sql)
            for object_type, name, sql in rows
        }
    finally:
        expected.close()


def _validate_baseline_schema(connection: sqlite3.Connection) -> None:
    actual_rows = connection.execute(
        """
        SELECT type, name, sql FROM sqlite_master
        WHERE type IN ('table', 'index', 'trigger', 'view')
          AND name NOT LIKE 'sqlite_%'
        ORDER BY type, name
        """
    ).fetchall()
    actual = {
        f"{object_type}:{name}": _normalized_sql(sql)
        for object_type, name, sql in actual_rows
    }
    expected = _baseline_schema()
    if actual != expected:
        missing = sorted(set(expected) - set(actual))
        unexpected = sorted(set(actual) - set(expected))
        changed = sorted(
            key for key in set(actual) & set(expected)
            if actual[key] != expected[key]
        )
        details = []
        if missing:
            details.append(f"missing objects: {', '.join(missing)}")
        if unexpected:
            details.append(f"unexpected objects: {', '.join(unexpected)}")
        if changed:
            details.append(f"incompatible definitions: {', '.join(changed)}")
        raise DatabaseAdminError(
            "Database schema is not the supported CloudHeal baseline ("
            + "; ".join(details)
            + "). Preserve the file and inspect it before migrating."
        )
    actual_tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%'"
        )
    }
    if actual_tables != set(TABLE_NAMES):
        raise DatabaseAdminError(
            "Database schema does not contain exactly the supported tables"
        )


def get_schema_version(database_path: Path) -> int:
    with _database_lock(database_path, exclusive=False):
        connection = _readonly_connection(database_path)
        try:
            return _schema_version(connection)
        finally:
            connection.close()


def migration_status(database_path: Path) -> tuple[int, bool]:
    with _database_lock(database_path, exclusive=False):
        connection = _readonly_connection(database_path)
        try:
            version = _validate_schema_version(connection)
            return version, version < LATEST_SCHEMA_VERSION
        finally:
            connection.close()


def verify_database(database_path: Path) -> None:
    with _database_lock(database_path, exclusive=False):
        connection = _readonly_connection(database_path)
        try:
            version = _validate_schema_version(connection)
            if version != LATEST_SCHEMA_VERSION:
                raise DatabaseAdminError(
                    f"Database schema version {version} is not initialized. "
                    "Run `cloudheal-db migrate` before starting CloudHeal."
                )
        finally:
            connection.close()


def _apply_baseline(connection: sqlite3.Connection) -> None:
    for statement in _BASELINE_STATEMENTS:
        connection.execute(statement)


MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _apply_baseline,
}
SCHEMA_VALIDATORS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _validate_baseline_schema,
}


def _validate_schema_version(connection: sqlite3.Connection) -> int:
    version = _schema_version(connection)
    if version > LATEST_SCHEMA_VERSION:
        raise DatabaseAdminError(
            f"Database schema version {version} is newer than supported "
            f"version {LATEST_SCHEMA_VERSION}"
        )
    if version == 0:
        if not _is_empty_database(connection):
            _validate_baseline_schema(connection)
        return version
    validator = SCHEMA_VALIDATORS.get(version)
    if validator is None:
        raise DatabaseAdminError(
            f"Database schema version {version} is not supported"
        )
    validator(connection)
    return version


def initialize_database(database_path: Path) -> None:
    database_path = Path(database_path)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with _database_lock(database_path, exclusive=True):
        connection = _connect(database_path)
        try:
            version = _schema_version(connection)
            if version > LATEST_SCHEMA_VERSION:
                raise DatabaseAdminError(
                    f"Database schema version {version} is newer than "
                    f"supported version {LATEST_SCHEMA_VERSION}; refusing "
                    "to modify it."
                )
            if version == 0 and not _is_empty_database(connection):
                _validate_baseline_schema(connection)
            elif version > 0:
                _validate_schema_version(connection)

            if version < LATEST_SCHEMA_VERSION:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("BEGIN IMMEDIATE")
                try:
                    for target_version in range(
                        version + 1,
                        LATEST_SCHEMA_VERSION + 1,
                    ):
                        migration = MIGRATIONS.get(target_version)
                        if migration is None:
                            raise DatabaseAdminError(
                                f"Missing migration for schema version "
                                f"{target_version}"
                            )
                        if target_version == 1 and not _is_empty_database(
                            connection
                        ):
                            _validate_baseline_schema(connection)
                        else:
                            migration(connection)
                        validator = SCHEMA_VALIDATORS.get(target_version)
                        if validator is None:
                            raise DatabaseAdminError(
                                f"Missing schema validator for version "
                                f"{target_version}"
                            )
                        validator(connection)
                        connection.execute(
                            f"PRAGMA user_version = {target_version}"
                        )
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
            else:
                connection.execute("PRAGMA journal_mode = WAL")
        except sqlite3.Error as exc:
            raise DatabaseAdminError(
                f"SQLite migration failed: {exc}"
            ) from exc
        finally:
            connection.close()


def _row_counts(connection: sqlite3.Connection) -> dict[str, int]:
    return {
        table: int(
            connection.execute(
                f'SELECT COUNT(*) FROM "{table}"'
            ).fetchone()[0]
        )
        for table in TABLE_NAMES
    }


def _check_database(connection: sqlite3.Connection) -> tuple[str, int]:
    integrity = connection.execute("PRAGMA integrity_check").fetchall()
    integrity_result = "ok" if integrity == [("ok",)] else "failed"
    foreign_key_violations = len(
        connection.execute("PRAGMA foreign_key_check").fetchall()
    )
    if integrity_result != "ok":
        raise DatabaseAdminError("SQLite integrity check failed")
    if foreign_key_violations:
        raise DatabaseAdminError(
            f"SQLite foreign-key check found {foreign_key_violations} "
            "violation(s)"
        )
    return integrity_result, foreign_key_violations


def _check_supported_schema(connection: sqlite3.Connection) -> int:
    version = _validate_schema_version(connection)
    if version != 0 and version not in SCHEMA_VALIDATORS:
        raise DatabaseAdminError(f"Unsupported schema version: {version}")
    if version == 0 and _is_empty_database(connection):
        raise DatabaseAdminError("Database backup has no CloudHeal schema")
    return version


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_path(backup_path: Path) -> Path:
    return backup_path.with_name(backup_path.name + ".manifest.json")


def _application_version() -> str | None:
    try:
        return importlib.metadata.version("cloudheal-control-plane")
    except importlib.metadata.PackageNotFoundError:
        return None


def _write_json_temp(directory: Path, data: dict) -> Path:
    fd, filename = tempfile.mkstemp(
        prefix=".cloudheal-manifest-",
        suffix=".tmp",
        dir=directory,
    )
    path = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        return path
    except Exception:
        path.unlink(missing_ok=True)
        raise


def _open_backup_source(path: Path) -> sqlite3.Connection:
    return _readonly_connection(path)


def create_backup(
    source_path: Path,
    destination_path: Path,
) -> tuple[Path, Path]:
    source_path = Path(source_path).resolve()
    destination_path = Path(destination_path).resolve()
    manifest_path = _manifest_path(destination_path)
    if source_path == destination_path:
        raise DatabaseAdminError("Backup destination cannot be the source database")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    if destination_path.exists() or manifest_path.exists():
        raise DatabaseAdminError(
            "Backup destination or its manifest already exists; choose a new path"
        )

    fd, temp_name = tempfile.mkstemp(
        prefix=".cloudheal-backup-",
        suffix=".tmp",
        dir=destination_path.parent,
    )
    os.close(fd)
    temporary_backup = Path(temp_name)
    temporary_manifest: Path | None = None
    published_backup = False
    try:
        with _database_lock(source_path, exclusive=False):
            source = _open_backup_source(source_path)
            target = sqlite3.connect(temporary_backup, timeout=10.0)
            try:
                source.backup(target)
                target.execute("PRAGMA journal_mode = DELETE")
                target.commit()
                schema_version = _check_supported_schema(target)
                integrity_result, foreign_key_violations = _check_database(
                    target
                )
                counts = _row_counts(target)
            finally:
                target.close()
                source.close()

        manifest = {
            "backup_format_version": BACKUP_FORMAT_VERSION,
            "schema_version": schema_version,
            "created_at_utc": datetime.now(UTC).isoformat().replace(
                "+00:00",
                "Z",
            ),
            "sqlite_version": sqlite3.sqlite_version,
            "application_version": _application_version(),
            "tables": counts,
            "integrity_check": integrity_result,
            "foreign_key_check": {
                "result": "ok",
                "violations": foreign_key_violations,
            },
            "backup_size_bytes": temporary_backup.stat().st_size,
            "sha256": _sha256(temporary_backup),
        }
        temporary_manifest = _write_json_temp(
            destination_path.parent,
            manifest,
        )
        os.link(temporary_backup, destination_path)
        published_backup = True
        os.link(temporary_manifest, manifest_path)
        return destination_path, manifest_path
    except (sqlite3.Error, OSError) as exc:
        if published_backup:
            destination_path.unlink(missing_ok=True)
        if isinstance(exc, DatabaseAdminError):
            raise
        raise DatabaseAdminError(f"Could not create database backup: {exc}") from exc
    finally:
        temporary_backup.unlink(missing_ok=True)
        if temporary_manifest is not None:
            temporary_manifest.unlink(missing_ok=True)


def _load_manifest(path: Path) -> dict:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DatabaseAdminError("Backup manifest is unreadable or invalid") from exc
    if not isinstance(manifest, dict):
        raise DatabaseAdminError("Backup manifest must be a JSON object")
    return manifest


def _validate_manifest(
    backup_path: Path,
    manifest_path: Path,
    *,
    schema_version: int,
    counts: dict[str, int],
    integrity_result: str,
    foreign_key_violations: int,
) -> dict:
    manifest = _load_manifest(manifest_path)
    required = {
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
    if not required.issubset(manifest):
        raise DatabaseAdminError("Backup manifest is missing required fields")
    if set(manifest) != required:
        raise DatabaseAdminError("Backup manifest contains unexpected fields")
    if (
        type(manifest["backup_format_version"]) is not int
        or type(manifest["schema_version"]) is not int
        or type(manifest["backup_size_bytes"]) is not int
        or manifest["backup_size_bytes"] < 0
        or not isinstance(manifest["created_at_utc"], str)
        or not manifest["created_at_utc"].endswith("Z")
        or not isinstance(manifest["sqlite_version"], str)
        or not manifest["sqlite_version"]
        or (
            manifest["application_version"] is not None
            and not isinstance(manifest["application_version"], str)
        )
        or not isinstance(manifest["sha256"], str)
        or len(manifest["sha256"]) != 64
        or any(char not in "0123456789abcdef" for char in manifest["sha256"])
    ):
        raise DatabaseAdminError("Backup manifest contains invalid field values")
    try:
        timestamp = datetime.fromisoformat(
            manifest["created_at_utc"].replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise DatabaseAdminError(
            "Backup manifest creation timestamp is invalid"
        ) from exc
    if timestamp.utcoffset() != UTC.utcoffset(timestamp):
        raise DatabaseAdminError(
            "Backup manifest creation timestamp is not UTC"
        )
    if (
        not isinstance(manifest["tables"], dict)
        or set(manifest["tables"]) != set(TABLE_NAMES)
        or any(
            type(count) is not int or count < 0
            for count in manifest["tables"].values()
        )
    ):
        raise DatabaseAdminError("Backup manifest table counts are invalid")
    if manifest["backup_format_version"] != BACKUP_FORMAT_VERSION:
        raise DatabaseAdminError(
            "Backup manifest format version is not supported"
        )
    if manifest["schema_version"] != schema_version:
        raise DatabaseAdminError(
            "Backup manifest schema version does not match the database"
        )
    if manifest["tables"] != counts:
        raise DatabaseAdminError(
            "Backup manifest table row counts do not match the database"
        )
    if manifest["integrity_check"] != integrity_result:
        raise DatabaseAdminError(
            "Backup manifest integrity result does not match the database"
        )
    foreign_key_result = manifest["foreign_key_check"]
    if (
        not isinstance(foreign_key_result, dict)
        or set(foreign_key_result) != {"result", "violations"}
        or foreign_key_result["result"] != "ok"
        or type(foreign_key_result["violations"]) is not int
        or foreign_key_result["violations"] < 0
    ):
        raise DatabaseAdminError(
            "Backup manifest foreign-key result is invalid"
        )
    expected_fk = {
        "result": "ok",
        "violations": foreign_key_violations,
    }
    if manifest["foreign_key_check"] != expected_fk:
        raise DatabaseAdminError(
            "Backup manifest foreign-key result does not match the database"
        )
    if manifest["backup_size_bytes"] != backup_path.stat().st_size:
        raise DatabaseAdminError("Backup manifest file size does not match")
    if manifest["sha256"] != _sha256(backup_path):
        raise DatabaseAdminError("Backup SHA-256 checksum does not match manifest")
    return manifest


def _inspect_backup_file(backup_path: Path) -> dict:
    connection = _open_backup_source(backup_path)
    try:
        schema_version = _check_supported_schema(connection)
        integrity_result, foreign_key_violations = _check_database(connection)
        counts = _row_counts(connection)
    except sqlite3.Error as exc:
        raise DatabaseAdminError("Backup is not a valid SQLite database") from exc
    finally:
        connection.close()
    manifest = None
    return {
        "schema_version": schema_version,
        "tables": counts,
        "integrity_check": integrity_result,
        "foreign_key_check": {
            "result": "ok",
            "violations": foreign_key_violations,
        },
        "manifest": manifest,
    }


def validate_backup(
    backup_path: Path,
    manifest_path: Path | None = None,
) -> dict:
    backup_path = Path(backup_path).resolve()
    with _database_lock(backup_path, exclusive=False):
        result = _inspect_backup_file(backup_path)
        if manifest_path is not None:
            result["manifest"] = _validate_manifest(
                backup_path,
                Path(manifest_path),
                schema_version=result["schema_version"],
                counts=result["tables"],
                integrity_result=result["integrity_check"],
                foreign_key_violations=result["foreign_key_check"][
                    "violations"
                ],
            )
        return result


def show_manifest(backup_path: Path, manifest_path: Path | None = None) -> dict:
    path = Path(manifest_path) if manifest_path else _manifest_path(
        Path(backup_path)
    )
    manifest = _load_manifest(path)
    allowed = {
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
    return {key: manifest[key] for key in allowed if key in manifest}


def _checkpoint_existing_destination(path: Path) -> None:
    if not path.exists():
        return
    connection = _connect(path)
    try:
        _checkpoint_connection(connection)
    except sqlite3.Error as exc:
        raise DatabaseAdminError(
            "Could not safely prepare the existing destination database"
        ) from exc
    finally:
        connection.close()


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in {
            errno.EINVAL,
            errno.ENOTSUP,
            getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        }:
            raise
    finally:
        os.close(fd)


def _remove_database_sidecars(path: Path) -> None:
    path.with_name(path.name + "-wal").unlink(missing_ok=True)
    path.with_name(path.name + "-shm").unlink(missing_ok=True)


def _make_database_durable(path: Path) -> None:
    _checkpoint_existing_destination(path)
    _remove_database_sidecars(path)
    _fsync_file(path)
    _fsync_directory(path.parent)


def _checkpoint_connection(connection: sqlite3.Connection) -> None:
    result = connection.execute(
        "PRAGMA wal_checkpoint(TRUNCATE)"
    ).fetchone()
    if result is None or result[0] != 0:
        raise DatabaseAdminError("Could not checkpoint a staged database")
    if result[1] not in (-1, result[2]):
        raise DatabaseAdminError("Database checkpoint did not finish cleanly")


def _create_rollback_snapshot(destination_path: Path) -> Path:
    fd, filename = tempfile.mkstemp(
        prefix=".cloudheal-rollback-",
        suffix=".db",
        dir=destination_path.parent,
    )
    os.close(fd)
    snapshot_path = Path(filename)
    source: sqlite3.Connection | None = None
    target: sqlite3.Connection | None = None
    try:
        source = _connect(destination_path)
        target = sqlite3.connect(snapshot_path, timeout=10.0)
        source.backup(target)
        target.execute("PRAGMA journal_mode = WAL")
        target.commit()
        if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise DatabaseAdminError(
                "Could not verify the destination rollback snapshot"
            )
        _checkpoint_connection(target)
        target.close()
        target = None
        source.close()
        source = None
        _remove_database_sidecars(snapshot_path)
        _fsync_file(snapshot_path)
        _fsync_directory(destination_path.parent)
        return snapshot_path
    except Exception:
        if target is not None:
            target.close()
        if source is not None:
            source.close()
        snapshot_path.unlink(missing_ok=True)
        _remove_database_sidecars(snapshot_path)
        raise


def _copy_file_durably(source: Path, destination: Path) -> None:
    shutil.copyfile(source, destination)
    _fsync_file(destination)


def _restore_rollback_snapshot(
    snapshot_path: Path,
    destination_path: Path,
) -> None:
    fd, filename = tempfile.mkstemp(
        prefix=".cloudheal-rollback-restore-",
        suffix=".db",
        dir=destination_path.parent,
    )
    os.close(fd)
    staged_rollback = Path(filename)
    try:
        _copy_file_durably(snapshot_path, staged_rollback)
        _remove_database_sidecars(destination_path)
        _fsync_directory(destination_path.parent)
        os.replace(staged_rollback, destination_path)
        _fsync_directory(destination_path.parent)
        if _sha256(destination_path) != _sha256(snapshot_path):
            raise DatabaseAdminError(
                "Restored destination does not match the rollback snapshot"
            )
    finally:
        staged_rollback.unlink(missing_ok=True)
        _remove_database_sidecars(staged_rollback)


def _discard_rollback_snapshot(snapshot_path: Path) -> None:
    snapshot_path.unlink(missing_ok=True)
    _remove_database_sidecars(snapshot_path)
    _fsync_directory(snapshot_path.parent)


def restore_backup(
    backup_path: Path,
    destination_path: Path,
    *,
    manifest_path: Path | None = None,
    overwrite: bool = False,
) -> Path:
    backup_path = Path(backup_path).resolve()
    destination_path = Path(destination_path).resolve()
    if backup_path == destination_path:
        raise DatabaseAdminError("Restore destination cannot be the backup file")
    validation = validate_backup(backup_path, manifest_path)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=".cloudheal-restore-",
        suffix=".tmp",
        dir=destination_path.parent,
    )
    os.close(fd)
    temporary_database = Path(temp_name)
    rollback_snapshot: Path | None = None
    preserve_staged_restore = False
    try:
        with _database_lock(
            destination_path,
            exclusive=True,
            blocking=False,
        ):
            exists = destination_path.exists()
            if exists and not overwrite:
                raise DatabaseAdminError(
                    "Restore destination already exists; pass --overwrite "
                    "to replace it explicitly"
                )
            source = _open_backup_source(backup_path)
            target = sqlite3.connect(temporary_database, timeout=10.0)
            try:
                source.backup(target)
                target.execute("PRAGMA journal_mode = WAL")
                target.commit()
                version = _check_supported_schema(target)
                _check_database(target)
                counts = _row_counts(target)
                if (
                    version != validation["schema_version"]
                    or counts != validation["tables"]
                ):
                    raise DatabaseAdminError(
                        "Restored database does not match the validated backup"
                    )
                _checkpoint_connection(target)
            finally:
                target.close()
                source.close()
            _remove_database_sidecars(temporary_database)
            _fsync_file(temporary_database)
            _fsync_directory(destination_path.parent)
            staged = _inspect_backup_file(temporary_database)
            if (
                staged["schema_version"] != validation["schema_version"]
                or staged["tables"] != validation["tables"]
                or staged["integrity_check"] != "ok"
                or staged["foreign_key_check"]["violations"] != 0
            ):
                raise DatabaseAdminError(
                    "Staged restore failed verification"
                )
            _remove_database_sidecars(temporary_database)
            _fsync_directory(destination_path.parent)

            if exists:
                rollback_snapshot = _create_rollback_snapshot(destination_path)
                try:
                    _checkpoint_existing_destination(destination_path)
                    _remove_database_sidecars(destination_path)
                    _fsync_directory(destination_path.parent)
                    os.replace(temporary_database, destination_path)
                    _fsync_directory(destination_path.parent)
                    restored = _inspect_backup_file(destination_path)
                    if (
                        restored["schema_version"]
                        != validation["schema_version"]
                        or restored["tables"] != validation["tables"]
                        or restored["integrity_check"] != "ok"
                        or restored["foreign_key_check"]["violations"] != 0
                    ):
                        raise DatabaseAdminError(
                            "Restored database failed post-replacement verification"
                        )
                    _make_database_durable(destination_path)
                except Exception as restore_error:
                    try:
                        _restore_rollback_snapshot(
                            rollback_snapshot,
                            destination_path,
                        )
                    except Exception as rollback_error:
                        preserve_staged_restore = True
                        raise DatabaseAdminError(
                            "CRITICAL: restore failed and rollback could not be "
                            f"verified; recovery snapshot preserved at "
                            f"{rollback_snapshot}. Rollback error: "
                            f"{rollback_error}"
                        ) from restore_error
                    try:
                        _discard_rollback_snapshot(rollback_snapshot)
                    except OSError as cleanup_error:
                        raise DatabaseAdminError(
                            "Restore failed; the original destination was "
                            "restored, but rollback snapshot cleanup failed at "
                            f"{rollback_snapshot}: {cleanup_error}"
                        ) from restore_error
                    raise DatabaseAdminError(
                        "Restore failed; the original destination was restored"
                    ) from restore_error
                try:
                    _discard_rollback_snapshot(rollback_snapshot)
                except OSError as cleanup_error:
                    raise DatabaseAdminError(
                        "Restore succeeded, but rollback snapshot cleanup "
                        f"failed at {rollback_snapshot}: {cleanup_error}"
                    ) from cleanup_error
            else:
                published = False
                try:
                    _remove_database_sidecars(destination_path)
                    _fsync_directory(destination_path.parent)
                    os.link(temporary_database, destination_path)
                    published = True
                    temporary_database.unlink()
                    _fsync_directory(destination_path.parent)
                    restored = _inspect_backup_file(destination_path)
                    if (
                        restored["schema_version"]
                        != validation["schema_version"]
                        or restored["tables"] != validation["tables"]
                        or restored["integrity_check"] != "ok"
                        or restored["foreign_key_check"]["violations"] != 0
                    ):
                        raise DatabaseAdminError(
                            "Restored database failed post-replacement verification"
                        )
                    _make_database_durable(destination_path)
                except Exception as restore_error:
                    if published:
                        try:
                            _remove_database_sidecars(destination_path)
                            destination_path.unlink(missing_ok=True)
                            _fsync_directory(destination_path.parent)
                        except Exception as cleanup_error:
                            raise DatabaseAdminError(
                                "CRITICAL: restore failed and the incomplete "
                                f"destination could not be removed at "
                                f"{destination_path}. Cleanup error: "
                                f"{cleanup_error}"
                            ) from restore_error
                        raise DatabaseAdminError(
                            "Restore failed; the incomplete destination was removed"
                        ) from restore_error
                    raise
    except (sqlite3.Error, OSError) as exc:
        raise DatabaseAdminError(f"Could not restore database: {exc}") from exc
    finally:
        try:
            if not preserve_staged_restore:
                temporary_database.unlink(missing_ok=True)
                _remove_database_sidecars(temporary_database)
        except OSError as cleanup_error:
            active_error = sys.exception()
            note = (
                "Could not clean staged restore files "
                f"for {temporary_database}: {cleanup_error}"
            )
            if active_error is None:
                raise DatabaseAdminError(note) from cleanup_error
            active_error.add_note(note)
    return destination_path


def _default_database_path() -> Path:
    from cloudheal_control_plane.database import DB_PATH

    return Path(DB_PATH)


def _print_json(value: dict) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cloudheal-db",
        description=(
            "Inspect and manage CloudHeal SQLite databases. Checking never "
            "migrates; migrate explicitly before starting CloudHeal."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    version_parser = commands.add_parser("version", help="show schema version")
    version_parser.add_argument("--database", type=Path)
    check_parser = commands.add_parser(
        "check",
        help="check schema compatibility and pending migrations without changes",
    )
    check_parser.add_argument("--database", type=Path)
    migrate_parser = commands.add_parser(
        "migrate",
        help="apply pending migrations transactionally",
    )
    migrate_parser.add_argument("--database", type=Path)
    backup_parser = commands.add_parser(
        "backup",
        help="create a consistent SQLite backup and JSON manifest",
    )
    backup_parser.add_argument("--source", type=Path)
    backup_parser.add_argument("--destination", type=Path, required=True)
    validate_parser = commands.add_parser(
        "validate-backup",
        help="validate a backup and optional manifest",
    )
    validate_parser.add_argument("--source", type=Path, required=True)
    validate_parser.add_argument("--manifest", type=Path)
    manifest_parser = commands.add_parser(
        "manifest",
        help="show safe, whitelisted backup manifest information",
    )
    manifest_parser.add_argument("--source", type=Path, required=True)
    manifest_parser.add_argument("--manifest", type=Path)
    restore_parser = commands.add_parser(
        "restore",
        help="validate and restore a backup to a separate database path",
    )
    restore_parser.add_argument("--source", type=Path, required=True)
    restore_parser.add_argument("--destination", type=Path, required=True)
    restore_parser.add_argument("--manifest", type=Path)
    restore_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="explicitly replace an existing, inactive destination database",
    )
    args = parser.parse_args(argv)
    default_path = _default_database_path()
    try:
        if args.command == "version":
            path = args.database or default_path
            print(f"Database: {path}")
            print(f"Schema version: {get_schema_version(path)}")
        elif args.command == "check":
            path = args.database or default_path
            version, pending = migration_status(path)
            print(f"Database: {path}")
            print(f"Current schema version: {version}")
            print(f"Latest supported version: {LATEST_SCHEMA_VERSION}")
            print(f"Pending migrations: {'yes' if pending else 'no'}")
        elif args.command == "migrate":
            path = args.database or default_path
            initialize_database(path)
            print(
                f"Migrations applied; schema version "
                f"{get_schema_version(path)} ({path})"
            )
        elif args.command == "backup":
            source = args.source or default_path
            backup, manifest = create_backup(source, args.destination)
            print(f"Backup created: {backup}")
            print(f"Manifest created: {manifest}")
        elif args.command == "validate-backup":
            result = validate_backup(args.source, args.manifest)
            _print_json(result)
        elif args.command == "manifest":
            _print_json(show_manifest(args.source, args.manifest))
        elif args.command == "restore":
            destination = restore_backup(
                args.source,
                args.destination,
                manifest_path=args.manifest,
                overwrite=args.overwrite,
            )
            print(f"Backup restored and validated: {destination}")
        return 0
    except (DatabaseAdminError, OSError) as exc:
        print(f"cloudheal-db: {exc}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(
            f"cloudheal-db: SQLite operation failed: {exc}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
