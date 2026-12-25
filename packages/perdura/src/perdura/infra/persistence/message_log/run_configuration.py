"""Exact Run configuration reads from the owning SQLite materialization."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.partitions.configuration import (
    CONTEXT_RUN_CONFIGURATION,
    CONTEXT_RUN_CONFIGURATION_PART,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.messaging.actor_current_state import (
    ActorStateStoredRecord,
)
from perdura.kernel.messaging.actor_state_contracts import PartitionKind
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.run.configuration_parts import StoredRunConfiguration
from perdura.kernel.run.configuration_storage import RunConfigurationRef
from perdura.primitive.identities import LogPosition

from .current_state_record import CURRENT_STATE_RECORD_QUERY, stored_record
from .object_rows import SQLiteRows
from .schema import readonly_uri


def _record(
    connection: sqlite3.Connection,
    contract: PartitionKind,
    digest: str,
) -> ActorStateStoredRecord:
    cursor = connection.execute(
        CURRENT_STATE_RECORD_QUERY,
        (contract.partition.value, str(contract.key(digest))),
    )
    try:
        row = cursor.fetchone()
    finally:
        cursor.close()
    if row is None:
        raise ValueError("Run configuration reference has no body in its owner")
    return stored_record(tuple(row))


def _decoded(
    connection: sqlite3.Connection, record: ActorStateStoredRecord
) -> ResolvedContext:
    try:
        stored = CONTEXT_RUN_CONFIGURATION.decode_record(record)
        if not isinstance(stored, StoredRunConfiguration):
            return stored
        return stored.hydrate(
            lambda digest: (
                CONTEXT_RUN_CONFIGURATION_PART.decode_record(
                    _record(connection, CONTEXT_RUN_CONFIGURATION_PART, digest)
                ).value
            )
        )
    except RuntimeError as error:
        raise ValueError(f"Invalid stored Run configuration: {error}") from error


def read_stored_run_configuration(path: Path, digest: str) -> ResolvedContext:
    """Read one Run configuration of a store, and nothing else of it.

    Raises `ValueError` with the cause when its record or a part it names is
    absent or invalid.
    """

    with closing(sqlite3.connect(readonly_uri(path), uri=True)) as connection:
        connection.execute("BEGIN")
        return _decoded(
            connection, _record(connection, CONTEXT_RUN_CONFIGURATION, digest)
        )


def read_run_configuration(
    connection: sqlite3.Connection,
    reference: RunConfigurationRef,
    *,
    cache: dict[str, ResolvedContext],
) -> ResolvedContext:
    """The configuration a logged Run names, from the rows of its Context."""

    if reference.sha256 not in cache:
        rows = RowReader(SQLiteRows(connection, LogPosition(0)))
        cache[reference.sha256] = kept_configuration(rows, reference)
    return cache[reference.sha256]
