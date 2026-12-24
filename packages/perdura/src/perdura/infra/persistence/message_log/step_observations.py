"""Read a Step observation delta against earlier captures in the same log."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from perdura.kernel.context.message_migrations import CONTEXT_MESSAGE_MIGRATIONS
from perdura.kernel.execution.models import StepExecutionRecord
from perdura.kernel.execution.step_observation_delta import MAX_OBSERVATION_HOPS
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.run.step_storage import StoredStepExit
from perdura.primitive.identities import ContextId, MessageId, RunId, SchemaVersion

from .payload_bytes import decode_payload_bytes


@dataclass(frozen=True)
class RetainedStepCapture:
    position: int
    context_id: ContextId
    run_id: RunId
    execution: StepExecutionRecord | None


def hydrate_step_exit(
    connection: sqlite3.Connection,
    stored: StoredStepExit,
    *,
    position: int,
    identity: MessageId,
    cache: dict[MessageId, RetainedStepCapture],
    depth: int = 0,
) -> StepExitRecorded:
    def resolve(base: MessageId) -> StepExecutionRecord:
        prior = cache.get(base)
        if prior is None:
            if depth >= MAX_OBSERVATION_HOPS:
                raise ValueError("Step observation chain is too deep")
            cursor = connection.execute(
                """
                SELECT seq, schema_version, data_json FROM message_log
                WHERE message_id = ? AND name = ? AND seq < ?
                """,
                (base, STEP_EXIT_RECORDED, position),
            )
            try:
                row = cursor.fetchone()
            finally:
                cursor.close()
            if row is None:
                raise ValueError("Step observation references an absent or later exit")
            earlier_position, version, payload = row
            earlier = StoredStepExit.model_validate(
                CONTEXT_MESSAGE_MIGRATIONS[STEP_EXIT_RECORDED]
                .migrate_from(
                    json.loads(decode_payload_bytes(payload)),
                    from_version=SchemaVersion(version),
                )
                .payload
            )
            if (earlier.context_id, earlier.run_id) != (
                stored.context_id,
                stored.run_id,
            ):
                raise ValueError(
                    "Step observation base belongs to another Context or Run"
                )
            hydrate_step_exit(
                connection,
                earlier,
                position=earlier_position,
                identity=base,
                cache=cache,
                depth=depth + 1,
            )
            prior = cache[base]
        if (
            prior.position >= position
            or (prior.context_id, prior.run_id) != (stored.context_id, stored.run_id)
            or prior.execution is None
        ):
            raise ValueError(
                "Step observation requires an earlier capture of the same Run"
            )
        return prior.execution

    logical = stored.hydrate(resolve)
    cache[identity] = RetainedStepCapture(
        position, logical.context_id, logical.run_id, logical.execution
    )
    return logical
