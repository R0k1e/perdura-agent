"""Recorded Runs and Steps as the released-store upgrade keeps them.

A history built from Runs and Steps goes through the upgrade's own reading of
a released store, so what a reader sees here is what it sees after a real
upgrade: Inferences, CodeRuns, model turns and the archive, and no Run or Step.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import replace

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationPhase
from perdura.infra.persistence.message_log.released_upgrade.retired_work import (
    read_retired_work,
)
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.conversation_lineage import ConversationLineage
from perdura.kernel.context.current_state import CONTEXT_PARTITION_PROJECTIONS
from perdura.kernel.context.partitions.legacy_execution import CONTEXT_RUN
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionState
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.messaging.actor_state_planning import initial_partition_delta
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import MessageId, OccurredAt, OperationId, RunId

from helpers.long_context_history import LongContext

_TABLES = """
CREATE TABLE actor_state_root (singleton INTEGER, scope TEXT, owner_id TEXT);
CREATE TABLE message_log (
    seq INTEGER PRIMARY KEY, message_id TEXT, name TEXT, data_json BLOB, occurred_at REAL
);
CREATE TABLE actor_state_record (
    partition TEXT, record_key TEXT, ordinal INTEGER, payload_json TEXT
);
"""


def _released_rows(state: ContextState) -> Iterable[tuple[str, str, int, str]]:
    """The rows the upgrade reads a Context's retired work from."""

    legacy = CONTEXT_RUN.partition
    for projection in CONTEXT_PARTITION_PROJECTIONS:
        if projection.partition is legacy:
            delta = initial_partition_delta(
                partition=legacy, values=projection.read_values(state)
            )
            for value in delta.upserts:
                yield (
                    legacy.value,
                    str(value.record_key),
                    value.ordinal,
                    value.payload_json,
                )
    operations = state.operations.operations
    for partition, held in (
        ("context.operation", operations),
        (
            "context.current_operation",
            tuple(
                item for item in operations if item.phase is not OperationPhase.SETTLED
            ),
        ),
    ):
        for index, operation in enumerate(held):
            yield (
                partition,
                str(operation.operation_id),
                index,
                json.dumps(operation.model_dump(mode="json")),
            )


def _with_recorded_messages(run: RunRecord) -> RunRecord:
    """The Run with what every stored Run records, where a history omits it."""

    invocation = run.invocation
    if invocation.communication_origin is None and invocation.wake_message_id is None:
        invocation = invocation.model_copy(
            update={"wake_message_id": MessageId(f"{invocation.run_id}:wake")}
        )
    return run.model_copy(
        update={
            "invocation": invocation,
            "admitted_at": run.admitted_at or run.started_at or OccurredAt(1.0),
            "admitted_message_id": run.admitted_message_id
            or MessageId(f"{invocation.run_id}:admitted"),
            "transition_message_id": run.transition_message_id
            or MessageId(f"{invocation.run_id}:transition"),
        }
    )


def with_released_run(
    state: ContextState,
    run_id: RunId,
    lineage: ContextLineage | None = None,
    *,
    configuration: ResolvedContext | None = None,
    phase: RunPhase = RunPhase.SUCCEEDED,
) -> ContextState:
    """The Context with one more Run, as a released build stored it."""

    record = state.record
    if record.responsible_endpoint_id is None:
        raise ValueError("A Run needs the endpoint that answers for it")
    driver = state.communication.endpoint(
        record.responsible_endpoint_id
    ).endpoint.descriptor
    if not isinstance(driver, ContextEndpointDescriptor):
        raise ValueError("A Run is answered by its own Context")
    run = RunRecord(
        permission_goal_epoch=record.permission_goal_epoch,
        invocation=RunInvocation(
            context_id=record.context_id,
            run_id=run_id,
            operation_id=OperationId(f"{run_id}:admission"),
        ),
        responsible_endpoint_id=record.responsible_endpoint_id,
        driver=driver.driver,
        configuration=configuration
        or resolve_context(lineage or ContextLineage(nodes=(record,))),
        phase=phase,
        attempt=AttemptOrdinal(1),
        admitted_message_id=MessageId(f"{run_id}:admitted"),
        admitted_at=OccurredAt(1),
        started_at=OccurredAt(2),
        settled_at=OccurredAt(3) if phase is RunPhase.SUCCEEDED else None,
        system_recovery_ceiling=3,
    )
    return state.model_copy(update={"runs": (*state.runs, run)})


def _last_recorded(state: ContextState) -> float:
    """When the Host that wrote the history stopped."""

    return max(
        (
            float(at)
            for at in (
                *(run.admitted_at for run in state.runs),
                *(run.settled_at for run in state.runs),
                *(step.started_at for step in state.steps),
                *(step.terminal_at for step in state.steps),
            )
            if at is not None
        ),
        default=0.0,
    )


def upgraded_state(state: ContextState) -> ContextState:
    """The state a Context has once the upgrade converted its Runs and Steps."""

    state = state.model_copy(
        update={"runs": tuple(_with_recorded_messages(run) for run in state.runs)}
    )

    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(_TABLES)
        connection.execute(
            "INSERT INTO actor_state_root VALUES (1, 'context', ?)",
            (str(state.record.context_id),),
        )
        connection.execute(
            "INSERT INTO message_log (occurred_at) VALUES (?)", (_last_recorded(state),)
        )
        connection.executemany(
            "INSERT INTO actor_state_record VALUES (?, ?, ?, ?)", _released_rows(state)
        )
        work = read_retired_work(connection)
    if work is None:
        return state
    for run in state.runs:
        if not isinstance(run.configuration, UnreadRunConfiguration):
            state = state.with_inference_configuration(run.configuration)
    return state.model_copy(
        update={
            "runs": (),
            "steps": (),
            "run_names": (),
            "step_prompts": StepPromptState(),
            "prompt_definitions": PromptDefinitionState(),
            "conversation": ConversationLineage(),
            "operations": NativeOperationState(
                operations=tuple(
                    NativeOperationRecord.model_validate(item)
                    for item in work.operations["context.operation"]
                )
            ),
            "archived_code_runs": work.archive,
            "code_runs": state.code_runs.model_copy(
                update={
                    "admissions": work.admissions,
                    "records": work.records,
                    "turns": work.turns,
                    "settled": work.settled,
                }
            ),
        }
    )


def upgraded(history: LongContext) -> LongContext:
    """The history of a store the upgrade converted; its Messages stay as written."""

    return replace(history, state=upgraded_state(history.state))
