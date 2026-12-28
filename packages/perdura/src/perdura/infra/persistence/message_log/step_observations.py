"""Read a Step observation delta against earlier captures in the same log."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.kernel.context.archived_code_run import ArchivedTurn
from perdura.kernel.context.code_run_state import CodeRunId, NamespaceWriter
from perdura.kernel.context.message_migrations import CONTEXT_MESSAGE_MIGRATIONS
from perdura.kernel.context.namespace_rows import NamespaceSnapshot, NamespaceWindow
from perdura.kernel.execution.models import StepExecutionRecord
from perdura.kernel.execution.step_observation_delta import MAX_OBSERVATION_HOPS
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.run.step_storage import StoredStepExit
from perdura.primitive.identities import ContextId, MessageId, RunId, SchemaVersion
from pydantic import AliasPath, BaseModel, Field

from .payload_bytes import decode_payload_bytes


@dataclass(frozen=True)
class RetainedStepCapture:
    position: int
    context_id: ContextId
    run_id: RunId
    execution: StepExecutionRecord | None


class StepRequest(BaseModel):
    step_id: str = Field(validation_alias=AliasPath("prompt", "step_id"))
    turn: ArchivedTurn = Field(validation_alias=AliasPath("prompt", "turn"))
    before: AgentDataPlaneNamespaceObservation | None = Field(
        default=None,
        validation_alias=AliasPath(
            "prompt", "turn", "state_context", "namespace_observation"
        ),
    )


def step_window(asked: StepRequest, exit: StepExitRecorded) -> NamespaceWindow | None:
    """The Step compared its own published observation with the one it read."""

    if exit.execution is None or exit.execution.namespace_observation is None:
        return None
    if asked.step_id != exit.step_id:
        return None
    after = exit.execution.namespace_observation.to_agent_observation()
    writers = {
        *(item.last_changed_step_id for item in after.variables),
        *(item.last_modified_step_id for item in after.functions),
    }
    return NamespaceWindow(
        asked.before,
        NamespaceSnapshot(
            claim_id=MessageId(exit.step_id),
            observation=after,
            lifetimes=(),
            writers=tuple(
                NamespaceWriter(claim_id=MessageId(step), code_run_id=CodeRunId(step))
                for step in sorted(str(item) for item in writers if item is not None)
            ),
        ),
    )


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
