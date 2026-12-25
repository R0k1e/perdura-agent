"""Real Context commands write only the SQLite rows they change."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from helpers.active_code_run import active_code_run
from helpers.actor_deadline import actor_test_deadline
from helpers.context_view import ContextView, view_context
from helpers.native_external_runs import NativeExternalRuns
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    OperationOutcome,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    OccurredAt,
    OperationId,
    RunId,
)
from perdura.primitive.operation_identity import (
    FIRST_SANDBOX_OPERATION_ORDINAL,
    derive_operation_id,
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
    records = (
        (
            request,
            RecordOperation(
                operation_id=operation_id,
                occurred_at=OccurredAt(100 + ordinal),
                request=RecordSyscallRequest(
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
        ),
        (
            started,
            RecordOperation(
                operation_id=operation_id,
                occurred_at=OccurredAt(100.1 + ordinal),
                started=RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=derive_message_id(started, 0),
                    occurred_at=OccurredAt(100.1 + ordinal),
                ),
            ),
        ),
        (
            success,
            RecordOperation(
                operation_id=operation_id,
                occurred_at=OccurredAt(100.2 + ordinal),
                end=OperationEnd(
                    outcome=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value={"bytes": "00" * 16}),
                ),
                end_message_id=derive_message_id(success, 0),
            ),
        ),
    )
    return tuple(
        Command(command_id=command_id, name=RECORD_OPERATION, data=data)
        for command_id, data in records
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


def _query(store: Path, sql: str, *values: object) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(store)
    try:
        return connection.execute(sql, values).fetchall()
    finally:
        connection.close()


def _operation_numbers(store: Path) -> dict[str, int]:
    """Where each call stands among the rows, which is the order it is read in."""

    rows = _query(store, "SELECT key, number FROM object WHERE kind = 'operation'")
    return {str(key): int(str(number)) for key, number in rows}


def _rows_written_at(store: Path, position: LogPosition) -> tuple[tuple[str, str], ...]:
    rows = _query(
        store,
        "SELECT kind, key FROM object WHERE changed = ? ORDER BY kind, key",
        int(position),
    )
    return tuple((str(kind), str(key)) for kind, key in rows)


def _row_counts(store: Path) -> dict[str, int]:
    rows = _query(store, "SELECT kind, COUNT(*) FROM object GROUP BY kind")
    return {str(kind): int(str(count)) for kind, count in rows}


def _high_water(store: Path) -> int:
    ((position,),) = _query(store, "SELECT COALESCE(MAX(seq), 0) FROM message_log")
    return int(str(position))


@pytest.mark.anyio
async def test_a_syscall_writes_the_same_records_whatever_the_history_holds(
    tmp_path: Path,
) -> None:
    written: dict[int, tuple[int, ...]] = {}
    for history in (10, 200):
        root = tmp_path / f"history-{history}"
        async with active_code_run(root) as (opened, context_id, claim):
            origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
            await _grow(opened, context_id, None, origin, history)
            counts: list[int] = []
            for command in _syscall_commands(
                context_id=context_id, run_id=None, origin=origin, ordinal=history
            ):
                receipt = await opened.commands.submit(
                    context_id, command, deadline=actor_test_deadline()
                )
                counts.append(
                    len(
                        _rows_written_at(
                            context_store_path(root, context_id), receipt.last_position
                        )
                    )
                )
            written[history] = tuple(counts)
    assert all(written[10])
    assert written[10] == written[200]


@pytest.mark.anyio
async def test_an_existing_operation_keeps_its_stored_position(tmp_path: Path) -> None:
    async with active_code_run(tmp_path) as (opened, context_id, claim):
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        await _grow(opened, context_id, None, origin, 12)
        store = context_store_path(tmp_path, context_id)
        before = _operation_numbers(store)
        assert len(before) == 12
        for ordinal in range(12, 16):
            for command in _syscall_commands(
                context_id=context_id, run_id=None, origin=origin, ordinal=ordinal
            ):
                await opened.commands.submit(
                    context_id, command, deadline=actor_test_deadline()
                )
                after = _operation_numbers(store)
                assert {key: after[key] for key in before} == before
                before = after


@pytest.mark.anyio
async def test_an_unchanged_record_is_neither_serialized_nor_written(
    tmp_path: Path,
) -> None:
    async with active_code_run(tmp_path) as (opened, context_id, claim):
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        await _grow(opened, context_id, None, origin, 6)
        request, *_ = _syscall_commands(
            context_id=context_id, run_id=None, origin=origin, ordinal=6
        )
        receipt = await opened.commands.submit(
            context_id, request, deadline=actor_test_deadline()
        )
        state = await view_context(opened.contexts, context_id)
        appended = state.operations[-1]
        assert _rows_written_at(
            context_store_path(tmp_path, context_id), receipt.last_position
        ) == (("operation", str(appended.operation_id)),)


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
        live = await view_context(opened.contexts, context_id)
        assert len(live.operations_of(claim.claim_id)) == 9
        assert len(live.open_operations) == 1
        definitions = opened.contexts.message_definitions
    log = await SQLiteMessageLog.open(
        context_store_path(tmp_path, context_id),
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(context_id)),
        validate_history=False,
    )
    try:
        recovered = await log.read_rows(
            lambda rows, position: ContextView.of(ContextRows(rows, position))
        )
    finally:
        await log.close()
    assert recovered.record == live.record
    assert recovered.operations == live.operations
    assert recovered.open_operations == live.open_operations


@pytest.mark.anyio
async def test_committed_messages_add_records_only_for_the_entities_they_create(
    tmp_path: Path,
) -> None:
    async with active_code_run(tmp_path) as (opened, context_id, claim):
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        store = context_store_path(tmp_path, context_id)
        before = _row_counts(store)
        position_before = _high_water(store)
        await _grow(opened, context_id, None, origin, 6)
        after = _row_counts(store)
        assert _high_water(store) - position_before == 18
        grown = {
            kind: after[kind] - before.get(kind, 0)
            for kind in after
            if after[kind] != before.get(kind, 0)
        }
        assert grown == {"operation": 6}
        state = await view_context(opened.contexts, context_id)
        assert not state.open_operations
        assert len(state.operations_of(claim.claim_id)) == 6


pytestmark = pytest.mark.contract_family("runtime.storage")
