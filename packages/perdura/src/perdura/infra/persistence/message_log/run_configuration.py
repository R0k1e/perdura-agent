"""Exact Run configuration reads from the owning SQLite materialization."""

from __future__ import annotations

import sqlite3

from perdura.kernel.context.current_state_contracts import CONTEXT_RUN_CONFIGURATION
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.run.configuration_storage import RunConfigurationRef

from .current_state_record import CURRENT_STATE_RECORD_QUERY, stored_record


def read_run_configuration(
    connection: sqlite3.Connection,
    reference: RunConfigurationRef,
    *,
    command_tail: int,
    cache: dict[str, tuple[ResolvedContext, int]],
) -> ResolvedContext:
    if reference.sha256 not in cache:
        cursor = connection.execute(
            CURRENT_STATE_RECORD_QUERY,
            (
                CONTEXT_RUN_CONFIGURATION.partition,
                actor_state_record_key(reference.sha256),
            ),
        )
        try:
            row = cursor.fetchone()
        finally:
            cursor.close()
        if row is None:
            raise ValueError("Run configuration reference has no body in its owner")
        record = stored_record(tuple(row))
        try:
            configuration = CONTEXT_RUN_CONFIGURATION.decode_record(record)
        except RuntimeError as error:
            raise ValueError("Invalid stored Run configuration") from error
        cache[reference.sha256] = configuration, int(record.last_changed_position)
    configuration, recorded_at = cache[reference.sha256]
    if recorded_at > command_tail:
        raise ValueError("Run configuration was recorded after the referring command")
    return configuration
