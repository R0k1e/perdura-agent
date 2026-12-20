"""Exact Run configuration reads from the owning SQLite materialization."""

from __future__ import annotations

import sqlite3

from perdura.kernel.context.current_state_contracts import (
    CONTEXT_RUN_CONFIGURATION,
    CONTEXT_RUN_CONFIGURATION_PART,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.messaging.actor_current_state import (
    ActorStateStoredRecord,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
)
from perdura.kernel.run.configuration_parts import StoredRunConfiguration
from perdura.kernel.run.configuration_storage import RunConfigurationRef

from .current_state_record import CURRENT_STATE_RECORD_QUERY, stored_record


def _record(
    connection: sqlite3.Connection,
    contract: ActorStatePartitionDeclaration,
    digest: str,
) -> ActorStateStoredRecord:
    cursor = connection.execute(
        CURRENT_STATE_RECORD_QUERY,
        (contract.partition, actor_state_record_key(digest)),
    )
    try:
        row = cursor.fetchone()
    finally:
        cursor.close()
    if row is None:
        raise ValueError("Run configuration reference has no body in its owner")
    return stored_record(tuple(row))


def read_run_configuration(
    connection: sqlite3.Connection,
    reference: RunConfigurationRef,
    *,
    command_tail: int,
    cache: dict[str, tuple[ResolvedContext, int]],
) -> ResolvedContext:
    if reference.sha256 not in cache:
        record = _record(connection, CONTEXT_RUN_CONFIGURATION, reference.sha256)
        try:
            stored = CONTEXT_RUN_CONFIGURATION.decode_record(record)
            configuration = (
                stored.hydrate(
                    lambda digest: (
                        CONTEXT_RUN_CONFIGURATION_PART.decode_record(
                            _record(connection, CONTEXT_RUN_CONFIGURATION_PART, digest)
                        ).value
                    )
                )
                if isinstance(stored, StoredRunConfiguration)
                else stored
            )
        except RuntimeError as error:
            raise ValueError("Invalid stored Run configuration") from error
        cache[reference.sha256] = configuration, int(record.last_changed_position)
    configuration, recorded_at = cache[reference.sha256]
    if recorded_at > command_tail:
        raise ValueError("Run configuration was recorded after the referring command")
    return configuration
