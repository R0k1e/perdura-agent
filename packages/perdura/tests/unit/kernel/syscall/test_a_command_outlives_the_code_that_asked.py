"""A command starts for the call it belongs to, also after the code has ended."""

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_COMMAND = OperationId("command")


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    held = await open_lived_context(tmp_path / "domain.db")
    try:
        yield held
    finally:
        await held.close()


async def _asked_and_left(context: LivedContext) -> NativeOperationRecord:
    """A call that waits for an approval, whose code has ended."""

    claim = await context.runs("code")
    call = await context.calls(
        claim, "shell.external", {}, phase=OperationPhase.REQUEST_COMMITTED
    )
    await context.asks(call, MessageId("card"))
    await context.ends(claim)
    return await context.call(call.operation_id)


async def _goes_on(context: LivedContext, call: NativeOperationRecord) -> None:
    """The call starts, as it does once a person has approved it."""

    at = OccurredAt(context.time + 1.0)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=call.operation_id,
            occurred_at=at,
            started=RecordSyscallExecutionStarted(
                operation_id=call.operation_id,
                message_id=MessageId(f"{call.operation_id}:started"),
                occurred_at=at,
            ),
        ),
    )


async def _starts_its_command(
    context: LivedContext, call: NativeOperationRecord
) -> None:
    await _records(context, call, starter=call.operation_id)


async def _records(
    context: LivedContext,
    call: NativeOperationRecord,
    *,
    starter: OperationId | None = None,
    end: OperationEnd | None = None,
) -> None:
    assert isinstance(call.origin, CodeRunOperationOrigin)
    at = OccurredAt(context.time + 1.0)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=_COMMAND,
            occurred_at=at,
            request=RecordSyscallRequest(
                operation_id=_COMMAND,
                context_id=call.context_id,
                run_id=None,
                origin=call.origin,
                request=SyscallRequest(
                    name=SyscallName("shell.external"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={},
                ),
                message_id=MessageId("command:requested"),
                occurred_at=at,
                deadline_at=None,
                host_handle_source_operation_id=starter,
            ),
            started=RecordSyscallExecutionStarted(
                operation_id=_COMMAND,
                message_id=MessageId("command:started"),
                occurred_at=at,
            ),
            end=end,
            end_message_id=None if end is None else MessageId("command:ended"),
        ),
    )


async def _command(context: LivedContext) -> NativeOperationRecord | None:
    return await context.store.read(lambda rows: rows.get(OPERATION, str(_COMMAND)))


async def test_an_approved_call_starts_its_command_after_its_code_ended(
    context: LivedContext,
) -> None:
    call = await _asked_and_left(context)
    await _goes_on(context, call)

    await _starts_its_command(context, call)

    assert (await context.call(_COMMAND)).phase is OperationPhase.EXECUTING


async def test_a_call_that_is_not_approved_starts_no_command(
    context: LivedContext,
) -> None:
    call = await _asked_and_left(context)

    with pytest.raises(ContextCommandRefused):
        await _starts_its_command(context, call)

    assert await _command(context) is None


@pytest.mark.parametrize(
    "moves_on",
    [
        pytest.param(LivedContext.stops, id="cancelled"),
        pytest.param(LivedContext.pauses, id="paused"),
        pytest.param(lambda held: held.is_told("Do this instead."), id="told anew"),
    ],
)
async def test_an_approved_call_of_work_that_moved_on_starts_no_command(
    context: LivedContext, moves_on: Callable[[LivedContext], Awaitable[None]]
) -> None:
    call = await _asked_and_left(context)
    await _goes_on(context, call)
    await moves_on(context)

    with pytest.raises(ContextCommandRefused):
        await _starts_its_command(context, call)

    assert await _command(context) is None


async def test_ended_code_makes_no_call_of_its_own(context: LivedContext) -> None:
    call = await _asked_and_left(context)
    await _goes_on(context, call)

    with pytest.raises(ContextCommandRefused):
        await _records(context, call)


async def test_what_code_did_before_new_instructions_is_recorded(
    context: LivedContext,
) -> None:
    call = await context.calls(await context.runs("code"), "web.request", {})
    await context.is_told("Do this instead.")

    with pytest.raises(ContextCommandRefused):
        await _records(context, call)
    await _records(
        context,
        call,
        end=OperationEnd(
            outcome=OperationOutcome.SUCCEEDED, result=SyscallResult(value={})
        ),
    )

    assert (await context.call(_COMMAND)).outcome is OperationOutcome.SUCCEEDED
