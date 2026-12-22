"""Real Context commands write only their changed SQLite current-state records."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from helpers.active_code_run import active_code_run
from helpers.actor_deadline import actor_test_deadline
from helpers.native_active_run import native_active_run
from helpers.native_external_runs import NativeExternalRuns
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.execution.models import StepOutput, StepTerminal, StepTerminalKind
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.kernel.run.commands import RecordStepExit, RunContinue
from perdura.kernel.run.context_budget_unrelievable import (
    RECORD_CONTEXT_BUDGET_UNRELIEVABLE,
    RecordContextBudgetUnrelievable,
)
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    RecordSyscallSuccess,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)
from perdura.primitive.operation_identity import (
    FIRST_SANDBOX_OPERATION_ORDINAL,
    derive_operation_id,
)

_OPERATION_PARTITION = ActorStatePartition.CONTEXT_OPERATION.value
# Unsettled Operations are current state too, copied in the same commit.
_CURRENT_OPERATION_PARTITION = ActorStatePartition.CONTEXT_CURRENT_OPERATION.value
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:commit-cost"),
)


def _syscall_commands(
    *,
    context_id: ContextId,
    run_id: RunId | None,
    ordinal: int,
    origin: StepOperationOrigin | CodeRunOperationOrigin,
) -> tuple[Command, ...]:
    owner_id = (
        origin.step_id
        if isinstance(origin, StepOperationOrigin)
        else origin.claim_message_id
    )
    operation_id = OperationId(
        derive_operation_id(
            step_id=str(owner_id),
            operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL + ordinal,
        )
    )
    request = CommandId(f"syscall-request-{ordinal:04d}")
    started = CommandId(f"syscall-started-{ordinal:04d}")
    success = CommandId(f"syscall-success-{ordinal:04d}")
    return (
        Command(
            command_id=request,
            name=RECORD_SYSCALL_REQUEST,
            data=RecordSyscallRequest(
                host_handle_source_operation_id=None,
                operation_id=operation_id,
                context_id=context_id,
                run_id=run_id,
                origin=origin,
                request=SyscallRequest(
                    name=SyscallName("shell.execute"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={"count": 16},
                ),
                message_id=derive_message_id(request, 0),
                occurred_at=OccurredAt(100 + ordinal),
                deadline_at=None,
            ),
        ),
        Command(
            command_id=started,
            name=RECORD_SYSCALL_EXECUTION_STARTED,
            data=RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=derive_message_id(started, 0),
                occurred_at=OccurredAt(100.1 + ordinal),
            ),
        ),
        Command(
            command_id=success,
            name=RECORD_SYSCALL_SUCCESS,
            data=RecordSyscallSuccess(
                operation_id=operation_id,
                result=SyscallResult(value={"bytes": "00" * 16}),
                message_id=derive_message_id(success, 0),
                occurred_at=OccurredAt(100.2 + ordinal),
            ),
        ),
    )


async def _grow(
    opened: NativeExternalRuns,
    context_id: ContextId,
    run_id: RunId | None,
    origin: StepOperationOrigin | CodeRunOperationOrigin,
    count: int,
) -> None:
    for ordinal in range(count):
        for command in _syscall_commands(
            context_id=context_id, run_id=run_id, origin=origin, ordinal=ordinal
        ):
            await opened.commands.submit(
                context_id, command, deadline=actor_test_deadline()
            )


def _operation_ordinals(store: Path) -> dict[str, int]:
    connection = sqlite3.connect(store)
    try:
        rows = connection.execute(
            """
            SELECT record_key, ordinal
            FROM actor_state_record
            WHERE partition = ?
            """,
            (ActorStatePartition.CONTEXT_OPERATION.value,),
        ).fetchall()
    finally:
        connection.close()
    return {record_key: ordinal for record_key, ordinal in rows}


def _records_written_at(store: Path, position: LogPosition) -> tuple[str, ...]:
    connection = sqlite3.connect(store)
    try:
        rows = connection.execute(
            """
            SELECT partition, record_key
            FROM actor_state_record
            WHERE last_changed_position = ?
            ORDER BY partition, record_key
            """,
            (int(position),),
        ).fetchall()
    finally:
        connection.close()
    return tuple(f"{partition}\0{record_key}" for partition, record_key in rows)


@pytest.mark.anyio
async def test_a_syscall_writes_the_same_records_whatever_the_history_holds(
    tmp_path: Path,
) -> None:
    written: dict[int, tuple[int, ...]] = {}
    for history in (10, 200):
        root = tmp_path / f"history-{history}"
        async with active_code_run(root) as (opened, context_id, claim):
            origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
            await _grow(
                opened,
                context_id,
                None,
                origin,
                history,
            )
            counts: list[int] = []
            for command in _syscall_commands(
                context_id=context_id,
                run_id=None,
                origin=origin,
                ordinal=history,
            ):
                receipt = await opened.commands.submit(
                    context_id, command, deadline=actor_test_deadline()
                )
                counts.append(
                    len(
                        _records_written_at(
                            context_store_path(root, context_id), receipt.last_position
                        )
                    )
                )
            written[history] = tuple(counts)
    assert written[10] == written[200]


@pytest.mark.anyio
async def test_an_existing_operation_keeps_its_stored_position(tmp_path: Path) -> None:
    async with active_code_run(tmp_path) as (opened, context_id, claim):
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        await _grow(
            opened,
            context_id,
            None,
            origin,
            12,
        )
        store = context_store_path(tmp_path, context_id)
        before = _operation_ordinals(store)
        for ordinal in range(12, 16):
            for command in _syscall_commands(
                context_id=context_id,
                run_id=None,
                origin=origin,
                ordinal=ordinal,
            ):
                await opened.commands.submit(
                    context_id, command, deadline=actor_test_deadline()
                )
                after = _operation_ordinals(store)
                assert {key: after[key] for key in before} == before
                before = after


@pytest.mark.anyio
async def test_an_unchanged_record_is_neither_serialized_nor_written(
    tmp_path: Path,
) -> None:
    async with active_code_run(tmp_path) as (opened, context_id, claim):
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        await _grow(
            opened,
            context_id,
            None,
            origin,
            6,
        )
        request, *_ = _syscall_commands(
            context_id=context_id,
            run_id=None,
            origin=origin,
            ordinal=6,
        )
        receipt = await opened.commands.submit(
            context_id, request, deadline=actor_test_deadline()
        )
        state = await opened.contexts.snapshot(context_id)
        appended = state.operations.operations[-1]
        assert _records_written_at(
            context_store_path(tmp_path, context_id), receipt.last_position
        ) == (
            f"{_CURRENT_OPERATION_PARTITION}\0{appended.operation_id}",
            f"{_OPERATION_PARTITION}\0{appended.operation_id}",
        )


@pytest.mark.anyio
async def test_live_state_equals_the_state_recovered_from_the_store(
    tmp_path: Path,
) -> None:
    async with native_active_run(tmp_path) as (opened, context_id, run_id, step_id):
        await _grow(opened, context_id, run_id, StepOperationOrigin(step_id=step_id), 8)
        state = await opened.contexts.snapshot(context_id)
        step = state.step(step_id)
        command_id = CommandId("exit-before-crossing")
        await opened.commands.submit(
            context_id,
            Command(
                command_id=command_id,
                name=RECORD_STEP_EXIT,
                data=RecordStepExit(
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                    attempt=step.attempt,
                    terminal=StepTerminal(
                        kind=StepTerminalKind.COMPLETED,
                        output=StepOutput(value=None),
                        error=None,
                    ),
                    transition=RunContinue(),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=OccurredAt(300),
                    source=_SOURCE,
                ),
            ),
            deadline=actor_test_deadline(),
        )
        between = await opened.contexts.snapshot(context_id)
        crossing = ContextBudgetCrossing(
            step_index=between.next_step_seq(),
            projected_tokens=4096,
            context_window=2048,
        )
        command_id = CommandId("unrelievable")
        await opened.commands.submit(
            context_id,
            Command(
                command_id=command_id,
                name=RECORD_CONTEXT_BUDGET_UNRELIEVABLE,
                data=RecordContextBudgetUnrelievable(
                    context_id=context_id,
                    run_id=run_id,
                    crossing=crossing,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=OccurredAt(301),
                    source=_SOURCE,
                ),
            ),
            deadline=actor_test_deadline(),
        )
        live = await opened.contexts.snapshot(context_id)
        assert live.conversation.context_budget_crossings == (crossing,)
        definitions = opened.contexts.artifacts_for(context_id).message_definitions
    log = await SQLiteMessageLog.open(
        context_store_path(tmp_path, context_id),
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(context_id)),
        validate_history=False,
    )
    try:
        recovered = assemble_context_state(await log.read_complete_state())
    finally:
        await log.close()
    assert recovered == live


@pytest.mark.anyio
async def test_live_code_state_equals_the_state_recovered_from_the_store(
    tmp_path: Path,
) -> None:
    async with active_code_run(tmp_path) as (opened, context_id, claim):
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        await _grow(opened, context_id, None, origin, 8)
        request, *_ = _syscall_commands(
            context_id=context_id, run_id=None, origin=origin, ordinal=8
        )
        await opened.commands.submit(
            context_id, request, deadline=actor_test_deadline()
        )
        live = await opened.contexts.snapshot(context_id)
        assert len(live.operations.of_code_run(claim.claim_id)) == 9
        assert len(live.current_operations.operations) == 1
        definitions = opened.contexts.artifacts_for(context_id).message_definitions
    log = await SQLiteMessageLog.open(
        context_store_path(tmp_path, context_id),
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(context_id)),
        validate_history=False,
    )
    try:
        recovered = assemble_context_state(await log.read_complete_state())
    finally:
        await log.close()
    assert recovered == live


@pytest.mark.anyio
async def test_a_partition_count_is_checked_against_what_the_delta_did(
    tmp_path: Path,
) -> None:
    for history in (3, 60):
        root = tmp_path / f"count-{history}"
        async with active_code_run(root) as (opened, context_id, claim):
            origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
            await _grow(
                opened,
                context_id,
                None,
                origin,
                history + 1,
            )
            store = context_store_path(root, context_id)
            assert _descriptor_count(store, _OPERATION_PARTITION) == _row_count(
                store, _OPERATION_PARTITION
            )
    root = tmp_path / "count-disagrees"
    async with active_code_run(root) as (opened, context_id, claim):
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        await _grow(
            opened,
            context_id,
            None,
            origin,
            3,
        )
        store = context_store_path(root, context_id)
        with sqlite_transaction(store) as connection:
            connection.execute(
                "UPDATE actor_state_partition SET record_count = record_count + 1 WHERE partition = ?",
                (_OPERATION_PARTITION,),
            )
        position_before = _high_water(store)
        with pytest.raises(Exception, match="actor_state_record_count_mismatch"):
            for command in _syscall_commands(
                context_id=context_id,
                run_id=None,
                origin=origin,
                ordinal=3,
            ):
                await opened.commands.submit(
                    context_id, command, deadline=actor_test_deadline()
                )
        assert _high_water(store) == position_before


@pytest.mark.anyio
async def test_committed_messages_add_records_only_for_the_entities_they_create(
    tmp_path: Path,
) -> None:
    async with active_code_run(tmp_path) as (opened, context_id, claim):
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        store = context_store_path(tmp_path, context_id)
        before = _record_counts(store)
        position_before = _high_water(store)
        await _grow(
            opened,
            context_id,
            None,
            origin,
            6,
        )
        after = _record_counts(store)
        assert _high_water(store) - position_before == 18
        grown = {
            partition: after[partition] - before.get(partition, 0)
            for partition in after
            if after[partition] != before.get(partition, 0)
        }
        assert grown == {_OPERATION_PARTITION: 6}
        state = await opened.contexts.snapshot(context_id)
        assert not state.current_operations.operations
        assert len(state.operations.of_code_run(claim.claim_id)) == 6


def _record_counts(store: Path) -> dict[str, int]:
    connection = sqlite3.connect(store)
    try:
        rows = connection.execute(
            "SELECT partition, record_count FROM actor_state_partition"
        ).fetchall()
    finally:
        connection.close()
    return {str(partition): int(count) for partition, count in rows}


def _descriptor_count(store: Path, partition: str) -> int:
    connection = sqlite3.connect(store)
    try:
        row = connection.execute(
            "SELECT record_count FROM actor_state_partition WHERE partition = ?",
            (partition,),
        ).fetchone()
    finally:
        connection.close()
    return int(row[0])


def _row_count(store: Path, partition: str) -> int:
    connection = sqlite3.connect(store)
    try:
        row = connection.execute(
            "SELECT COUNT(*) FROM actor_state_record WHERE partition = ?",
            (partition,),
        ).fetchone()
    finally:
        connection.close()
    return int(row[0])


def _high_water(store: Path) -> int:
    connection = sqlite3.connect(store)
    try:
        row = connection.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM message_log"
        ).fetchone()
    finally:
        connection.close()
    return int(row[0])


pytestmark = pytest.mark.contract_family("runtime.storage")
