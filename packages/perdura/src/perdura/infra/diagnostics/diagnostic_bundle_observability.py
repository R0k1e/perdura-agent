"""Observability collector for diagnostic bundles."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from enum import Enum
from pathlib import Path

from perdura.infra.persistence.context.layout import context_store_path
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict

_DB_HEALTH_SCHEMA_VERSION = 1
_MAX_SAFE_INTEGRITY_CHECK_BYTES = 50 * 1024 * 1024
_OBSERVABILITY_PRODUCER = "sb4_observability_collector"
_MESSAGE_LOG_TABLE_COUNT_QUERIES = (
    ("message_log", "SELECT COUNT(*) FROM message_log"),
)


class ObservabilityFileContentType(str, Enum):
    JSON = "application/json"
    PLAIN_TEXT = "text/plain; charset=utf-8"


class ObservabilityWarning(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: str
    message: str


class ObservabilityFilePayload(BaseModel):
    model_config = ConfigDict(frozen=True)

    relative_path: str
    content_type: ObservabilityFileContentType
    producer_collector_name: str
    content: bytes


class ObservabilityCollectionResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    files: tuple[ObservabilityFilePayload, ...]
    warnings: tuple[ObservabilityWarning, ...]


class SqliteTableCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    row_count: int


class IntegrityCheckReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    attempted: bool
    result: str | None
    skipped_reason: str | None


class SqliteProbeReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    exists: bool
    readable: bool
    size_bytes: int | None
    wal_present: bool
    shm_present: bool
    user_version: int | None
    tables: tuple[SqliteTableCount, ...]
    integrity_check: IntegrityCheckReport
    error: str | None


class DbHealthReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: int
    generated_at: datetime
    context_id: str
    run_id: str
    message_log: SqliteProbeReport


def collect_diagnostic_bundle_observability(
    *,
    store_root: Path,
    context_id: str,
    run_id: str,
    generated_at: datetime,
) -> ObservabilityCollectionResult:
    message_log_path = context_store_path(store_root, ContextId(context_id))
    message_log_probe = _probe_sqlite_database(message_log_path)
    db_health = DbHealthReport(
        schema_version=_DB_HEALTH_SCHEMA_VERSION,
        generated_at=generated_at,
        context_id=context_id,
        run_id=run_id,
        message_log=message_log_probe,
    )

    warnings = _database_probe_warnings(message_log_probe=message_log_probe)
    files = (
        ObservabilityFilePayload(
            relative_path="observability/db-health.json",
            content_type=ObservabilityFileContentType.JSON,
            producer_collector_name=_OBSERVABILITY_PRODUCER,
            content=_json_bytes(db_health),
        ),
    )
    return ObservabilityCollectionResult(
        files=files,
        warnings=warnings,
    )


def _database_probe_warnings(
    *,
    message_log_probe: SqliteProbeReport,
) -> tuple[ObservabilityWarning, ...]:
    warnings: list[ObservabilityWarning] = []
    if not message_log_probe.exists:
        warnings.append(
            ObservabilityWarning(
                code="message_log_missing",
                message="Requested Context MessageLog is missing.",
            )
        )
    elif not message_log_probe.readable:
        warnings.append(
            ObservabilityWarning(
                code="message_log_unreadable",
                message="Requested Context MessageLog exists but is unreadable.",
            )
        )
    return tuple(warnings)


def _probe_sqlite_database(path: Path) -> SqliteProbeReport:
    resolved_path = path.resolve(strict=False)
    wal_path = Path(f"{resolved_path.as_posix()}-wal")
    shm_path = Path(f"{resolved_path.as_posix()}-shm")
    exists = resolved_path.exists()
    size_bytes = (
        resolved_path.stat().st_size if exists and resolved_path.is_file() else None
    )
    if not exists:
        return SqliteProbeReport(
            path=resolved_path.as_posix(),
            exists=False,
            readable=False,
            size_bytes=None,
            wal_present=wal_path.exists(),
            shm_present=shm_path.exists(),
            user_version=None,
            tables=(),
            integrity_check=IntegrityCheckReport(
                attempted=False,
                result=None,
                skipped_reason="database file missing",
            ),
            error=None,
        )

    try:
        connection = sqlite3.connect(_readonly_uri(resolved_path), uri=True)
    except sqlite3.Error as exc:
        return SqliteProbeReport(
            path=resolved_path.as_posix(),
            exists=True,
            readable=False,
            size_bytes=size_bytes,
            wal_present=wal_path.exists(),
            shm_present=shm_path.exists(),
            user_version=None,
            tables=(),
            integrity_check=IntegrityCheckReport(
                attempted=False,
                result=None,
                skipped_reason="connection failed",
            ),
            error=str(exc),
        )

    try:
        user_version = _read_pragma_user_version(connection)
        available_tables = _read_available_table_names(connection)
        table_queries = _MESSAGE_LOG_TABLE_COUNT_QUERIES
        tables = _read_table_counts(
            connection=connection,
            available_tables=available_tables,
            table_queries=table_queries,
        )
        integrity_check = _run_integrity_check(connection, size_bytes)
        return SqliteProbeReport(
            path=resolved_path.as_posix(),
            exists=True,
            readable=True,
            size_bytes=size_bytes,
            wal_present=wal_path.exists(),
            shm_present=shm_path.exists(),
            user_version=user_version,
            tables=tables,
            integrity_check=integrity_check,
            error=None,
        )
    except sqlite3.Error as exc:
        return SqliteProbeReport(
            path=resolved_path.as_posix(),
            exists=True,
            readable=False,
            size_bytes=size_bytes,
            wal_present=wal_path.exists(),
            shm_present=shm_path.exists(),
            user_version=None,
            tables=(),
            integrity_check=IntegrityCheckReport(
                attempted=False,
                result=None,
                skipped_reason="sqlite query failed",
            ),
            error=str(exc),
        )
    finally:
        connection.close()


def _readonly_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _read_pragma_user_version(connection: sqlite3.Connection) -> int:
    row = connection.execute("PRAGMA user_version").fetchone()
    if row is None:
        return 0
    value = row[0]
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return int(str(value))


def _read_available_table_names(connection: sqlite3.Connection) -> frozenset[str]:
    rows = connection.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
        """
    ).fetchall()
    return frozenset(str(row[0]) for row in rows)


def _read_table_counts(
    *,
    connection: sqlite3.Connection,
    available_tables: frozenset[str],
    table_queries: tuple[tuple[str, str], ...],
) -> tuple[SqliteTableCount, ...]:
    counts: list[SqliteTableCount] = []
    for table_name, query in table_queries:
        if table_name not in available_tables:
            continue
        count_row = connection.execute(query).fetchone()
        raw_count = 0 if count_row is None else count_row[0]
        row_count = (
            int(raw_count)
            if isinstance(raw_count, (int, float))
            else int(str(raw_count))
        )
        counts.append(SqliteTableCount(name=table_name, row_count=row_count))
    return tuple(counts)


def _run_integrity_check(
    connection: sqlite3.Connection, size_bytes: int | None
) -> IntegrityCheckReport:
    if size_bytes is not None and size_bytes > _MAX_SAFE_INTEGRITY_CHECK_BYTES:
        return IntegrityCheckReport(
            attempted=False,
            result=None,
            skipped_reason="database exceeds integrity-check size threshold",
        )
    row = connection.execute("PRAGMA integrity_check").fetchone()
    if row is None:
        return IntegrityCheckReport(
            attempted=True,
            result=None,
            skipped_reason=None,
        )
    return IntegrityCheckReport(
        attempted=True,
        result=str(row[0]),
        skipped_reason=None,
    )


def _json_bytes(model: BaseModel) -> bytes:
    return model.model_dump_json(indent=2).encode("utf-8") + b"\n"


__all__ = [
    "ObservabilityCollectionResult",
    "ObservabilityFileContentType",
    "ObservabilityFilePayload",
    "ObservabilityWarning",
    "collect_diagnostic_bundle_observability",
]
