"""The end of a call that outlived its code is one input, unless code reads it."""

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
)
from perdura.kernel.context.code_run_state import CodeRunClaim
from perdura.kernel.context.context_tail import settlement_text
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT, INPUT, active_inference
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallAuthorization,
)
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

pytestmark = pytest.mark.anyio

_READ = "operation.result.read"
_ENDS = [
    OperationOutcome.SUCCEEDED,
    OperationOutcome.FAILED,
    OperationOutcome.TIMED_OUT,
    OperationOutcome.CANCELLED,
    OperationOutcome.OUTCOME_UNKNOWN,
]


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    held = await open_lived_context(tmp_path / "domain.db")
    try:
        yield held
    finally:
        await held.close()


async def _left_running(
    context: LivedContext,
    name: str = "code",
    *,
    fired: bool = False,
    **submitted: object,
) -> NativeOperationRecord:
    """A command whose code ended while it ran.

    The Agent submitted that code, unless an event `fired` it.
    """

    inference = None if fired else await context.store.read(active_inference)
    if inference is None and not fired:
        inference = await context.answers(await context.hears("Start it."))
    claim = await context.runs(name, inference, turn=context.next_turn(), **submitted)
    call = await context.calls(claim, "shell.spawn", {}, gives_handle=True)
    await context.ends(claim, awaited=False)
    return call


async def _ends(
    context: LivedContext, call: NativeOperationRecord, outcome: OperationOutcome
) -> None:
    if outcome is OperationOutcome.SUCCEEDED:
        await context.returns(call, {"exit_code": 0})
    else:
        await context.breaks(call, outcome)


async def _untaken(context: LivedContext, call: NativeOperationRecord) -> int:
    """How many inputs nobody took tell of the end of this call."""

    entries = await context.store.read(lambda rows: rows.where(INPUT, "unclaimed", "1"))
    return sum(
        isinstance(entry.body, dict)
        and entry.body.get("operation_id") == call.operation_id
        for entry in entries
    )


@pytest.mark.parametrize("outcome", _ENDS)
async def test_every_end_after_the_code_is_one_input(
    context: LivedContext, outcome: OperationOutcome
) -> None:
    call = await _left_running(context)
    await _ends(context, call, outcome)
    assert await _untaken(context, call) == 1


async def test_an_end_before_the_code_is_told_by_the_settlement(
    context: LivedContext,
) -> None:
    claim = await context.runs("code")
    call = await context.calls(claim, "shell.spawn", {}, gives_handle=True)
    await context.breaks(call)
    await context.ends(claim, awaited=False)
    assert await _untaken(context, call) == 0


async def test_a_call_without_a_handle_is_not_told(context: LivedContext) -> None:
    claim = await context.runs("code")
    call = await context.calls(claim, "web.request", {})
    await context.ends(claim, awaited=False)
    await context.breaks(call, OperationOutcome.OUTCOME_UNKNOWN)
    assert await _untaken(context, call) == 0


async def test_what_the_agent_took_back_is_not_told(context: LivedContext) -> None:
    call = await _left_running(context)
    await context.breaks(call, OperationOutcome.CANCELLED, taken_back=True)
    assert await _untaken(context, call) == 0


@pytest.mark.parametrize(
    "moves_on",
    [
        pytest.param(LivedContext.stops, id="cancelled"),
        pytest.param(lambda held: held.is_told("Do this instead."), id="told anew"),
    ],
)
async def test_work_that_moved_on_is_not_told(
    context: LivedContext, moves_on: Callable[[LivedContext], Awaitable[None]]
) -> None:
    call = await _left_running(context)
    await moves_on(context)
    await context.returns(call, {"exit_code": 0})
    assert await _untaken(context, call) == 0


@pytest.mark.parametrize(
    ("submitted", "well", "badly"),
    [
        ({}, 1, 1),
        ({"notify": CodeRunNotify.ON_FAILURE}, 0, 1),
        ({"notify": CodeRunNotify.NEVER}, 0, 0),
        ({"fired": True}, 0, 1),
        ({"fired": True, "notify": CodeRunNotify.ALWAYS}, 1, 1),
        ({"fired": True, "notify": CodeRunNotify.NEVER}, 0, 0),
    ],
    ids=[
        "default",
        "on_failure",
        "never",
        "firing",
        "firing-always",
        "firing-never",
    ],
)
async def test_an_end_follows_the_setting_of_its_code(
    context: LivedContext, submitted: dict[str, object], well: int, badly: int
) -> None:
    good = await _left_running(context, "good", **submitted)
    bad = await _left_running(context, "bad", **submitted)
    await context.returns(good, {"exit_code": 0})
    await context.breaks(bad)
    assert await _untaken(context, good) == well
    assert await _untaken(context, bad) == badly


async def test_maintenance_is_told_of_no_end(context: LivedContext) -> None:
    maintenance = await context.maintains(await context.hears("Hello."))
    claim = await context.runs("code", maintenance, maintenance=True)
    call = await context.calls(claim, "shell.spawn", {}, gives_handle=True)
    await context.ends(claim, awaited=False)
    await context.breaks(call)
    assert await _untaken(context, call) == 0


async def _reads(
    context: LivedContext, call: NativeOperationRecord, reader: str = "reader"
) -> NativeOperationRecord:
    claim = await context.runs(reader)
    return await context.calls(claim, _READ, {"operation_id": call.operation_id})


async def test_code_that_waits_takes_the_end(context: LivedContext) -> None:
    call = await _left_running(context)
    read = await _reads(context, call)
    await context.returns(call, {"exit_code": 0})
    assert await _untaken(context, call) == 0
    await context.returns(read, {"status": "succeeded"})
    assert await _untaken(context, call) == 0


async def test_code_that_reads_later_takes_the_end(context: LivedContext) -> None:
    call = await _left_running(context)
    await context.returns(call, {"exit_code": 0})
    read = await _reads(context, call)
    assert await _untaken(context, call) == 0
    await context.returns(read, {"status": "succeeded"})
    assert await _untaken(context, call) == 0


@pytest.mark.parametrize("gives_up", ["cancelled", "empty"])
async def test_a_read_that_brought_nothing_gives_the_end_back(
    context: LivedContext, gives_up: str
) -> None:
    call = await _left_running(context)
    read = await _reads(context, call)
    await context.returns(call, {"exit_code": 0})
    if gives_up == "cancelled":
        await context.breaks(read, OperationOutcome.CANCELLED)
    else:
        await context.returns(read, None)
    assert await _untaken(context, call) == 1


async def test_a_second_reader_keeps_the_end_from_being_told(
    context: LivedContext,
) -> None:
    call = await _left_running(context)
    first = await _reads(context, call, "first")
    second = await _reads(context, call, "second")
    await context.returns(call, {"exit_code": 0})
    await context.returns(second, {"status": "succeeded"})
    await context.breaks(first, OperationOutcome.CANCELLED)
    assert await _untaken(context, call) == 0


async def test_a_reader_of_another_call_leaves_the_end(context: LivedContext) -> None:
    call = await _left_running(context, "one")
    other = await _left_running(context, "two")
    await _reads(context, other)
    await context.returns(call, {"exit_code": 0})
    assert await _untaken(context, call) == 1
    assert (await context.call(OperationId(other.operation_id))).phase is (
        OperationPhase.EXECUTING
    )


async def _approved(
    context: LivedContext, claim: CodeRunClaim
) -> NativeOperationRecord:
    """A call of this code that a person allowed and that has not started."""

    call = await context.calls(
        claim, "email.send", {}, phase=OperationPhase.REQUEST_COMMITTED
    )
    card = MessageId(f"card-{claim.code_run_id}")
    await context.asks(call, card)
    asked = (await context.call(call.operation_id)).authorization
    assert asked is not None
    at = OccurredAt(context.time + 1.0)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=call.operation_id,
            occurred_at=at,
            authorization=RecordSyscallAuthorization(
                operation_id=call.operation_id,
                authorization=OperationAuthorization(
                    state=OperationAuthorizationState.GRANTED,
                    request_message_ids=(card,),
                    goal_epoch=asked.goal_epoch,
                ),
                message_id=MessageId(f"{call.operation_id}:allowed"),
                occurred_at=at,
            ),
        ),
    )
    return await context.call(call.operation_id)


async def _settlement(context: LivedContext, name: str) -> str:
    settled = await context.store.read(lambda rows: rows.get(CODE_RUN_SETTLEMENT, name))
    assert settled is not None
    return settlement_text(settled)


async def test_a_limit_says_beside_each_other_what_ran_and_what_never_started(
    context: LivedContext,
) -> None:
    """One outcome of three calls: of one that ran on after its code, and of two
    that a person allowed and that never started, after their code and in it.
    """

    ran = await _left_running(context, "ran")
    assert ran.certainty is OperationOutcomeCertainty.RUNNING
    waiting = await context.runs("waiting")
    never = await _approved(context, waiting)
    await context.ends(waiting, awaited=False)
    live = await context.runs("inside")
    inside = await _approved(context, live)
    for call in (ran, never, inside):
        await context.breaks(call, OperationOutcome.TIMED_OUT)
    await context.ends(live, awaited=False)

    ended = [await context.call(call.operation_id) for call in (ran, never, inside)]
    assert [call.certainty for call in ended] == [
        OperationOutcomeCertainty.MAY_HAVE_RUN,
        OperationOutcomeCertainty.NOT_STARTED,
        OperationOutcomeCertainty.NOT_STARTED,
    ]
    assert [await _untaken(context, call) for call in ended] == [1, 1, 0]
    assert "shell.spawn: still running under its Handle" in await _settlement(
        context, "ran"
    )
    assert "email.send: timed_out before it started" in await _settlement(
        context, "inside"
    )
