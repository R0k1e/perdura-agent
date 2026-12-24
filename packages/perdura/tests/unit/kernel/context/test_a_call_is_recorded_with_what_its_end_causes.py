"""A call is one row, and its end settles in one commit what depended on it."""

from pathlib import Path

import pytest
from helpers.conversation_rows import AGENT, post
from helpers.lived_context import LivedContext, open_lived_context
from helpers.work_rows import work_item
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import INPUT, OPERATION, WORK_ITEM
from perdura.kernel.context.work.records import WorkWait, WorkWaitKind
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.kernel.syscall.interrupted_operation_recovery import (
    settle_interrupted_operation,
)
from perdura.kernel.syscall.operation_rows import calls_left_by_code
from perdura.primitive.identities import MessageId, OccurredAt

_WAIT = {"message_id": "question"}


async def _asked(tmp_path: Path) -> LivedContext:
    """The Agent has asked a question that nobody has answered yet."""

    context = await open_lived_context(tmp_path / "domain.db")
    await context.happens(POST_MESSAGE, post("question", sender=AGENT, at=context.time))
    return context


async def _answer(context: LivedContext, text: str = "yes") -> InboxEntry:
    await context.happens(
        POST_MESSAGE, post(text, at=context.time, reply_to="question")
    )
    return await _input(context, text)


async def _input(context: LivedContext, name: str) -> InboxEntry:
    held = await context.store.read(lambda rows: rows.get(INPUT, name))
    assert held is not None
    return held


async def test_every_stage_of_a_call_is_one_row_and_its_own_fact(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    call = await context.calls(await context.runs("code"), "files.list", {})
    assert call.phase is OperationPhase.EXECUTING
    ended = await context.returns(call, {"files": []})
    assert ended.outcome is OperationOutcome.SUCCEEDED
    assert ended.succeeded_result.value == {"files": []}
    assert await context.store.read(lambda rows: rows.all(OPERATION)) == (ended,)
    for stage in ("requested", "started", "ended"):
        fact = await context.message(MessageId(f"{call.operation_id}:{stage}"))
        assert getattr(fact.data, "operation_id", None) == call.operation_id
    await context.close()


async def test_a_call_needs_the_code_that_runs_and_ends_once(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    claim = await context.runs("code")
    call = await context.breaks(await context.calls(claim, "files.list", {}))
    with pytest.raises(CommandDecisionRefused, match="conflicting settlement"):
        await context.returns(call)
    await context.ends(claim)
    with pytest.raises(ContextCommandRefused, match="requires the live code"):
        await context.calls(claim, "files.list", {})
    replaced = await context.runs("replaced")
    await context.is_told("Do something else")
    with pytest.raises(ContextCommandRefused, match="requires the live code"):
        await context.calls(replaced, "files.list", {})
    assert await context.store.read(lambda rows: rows.all(OPERATION)) == (call,)
    await context.close()


@pytest.mark.parametrize("arrived_first", [False, True])
async def test_the_answer_a_wait_returns_is_the_one_it_took(
    tmp_path: Path, arrived_first: bool
) -> None:
    context = await _asked(tmp_path)
    claim = await context.runs("code")
    if arrived_first:
        assert (await _answer(context)).claimed_by is None
    wait = await context.calls(claim, AWAIT_MESSAGE_REPLY, dict(_WAIT))
    if not arrived_first:
        await _answer(context)
    taken = (await _input(context, "yes")).claimed_by
    assert taken is not None and taken.consumer_id == str(wait.operation_id)
    with pytest.raises(CommandDecisionRefused, match="must be the input its wait took"):
        await context.returns(wait, {"message_id": "another"})
    await context.returns(wait, {"message_id": "yes"})
    assert not (await _input(context, "yes")).ended
    await context.ends(claim)
    assert (await _input(context, "yes")).ended
    await context.close()


@pytest.mark.parametrize(
    ("outcome", "given_back"),
    [
        (OperationOutcome.TIMED_OUT, True),
        (OperationOutcome.CANCELLED, True),
        (OperationOutcome.OUTCOME_UNKNOWN, False),
    ],
)
async def test_a_wait_that_returns_nothing_gives_its_answer_back(
    tmp_path: Path, outcome: OperationOutcome, given_back: bool
) -> None:
    """A wait lost with its process keeps the answer until its code settles."""

    context = await _asked(tmp_path)
    wait = await context.calls(
        await context.runs("code"), AWAIT_MESSAGE_REPLY, dict(_WAIT)
    )
    await _answer(context)
    await context.breaks(wait, outcome)
    entry = await _input(context, "yes")
    assert (entry.claimed_by is None) is given_back
    assert not entry.ended
    if entry.claimed_by is not None:
        assert entry.claimed_by.kind is InputClaimKind.CODE
    await context.close()


@pytest.mark.parametrize("stopped", [False, True])
async def test_a_call_nobody_awaits_any_more_tells_the_agent_its_end(
    tmp_path: Path, stopped: bool
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    claim = await context.runs("code")
    call = await context.calls(
        claim, "email.send", {}, phase=OperationPhase.REQUEST_COMMITTED
    )
    await context.asks(call, MessageId("card"))
    assert await context.store.read(calls_left_by_code) == ()
    await context.ends(claim)
    (left,) = await context.store.read(calls_left_by_code)
    assert left.operation_id == call.operation_id
    if stopped:
        await context.stops()
    ended = await context.breaks(call)
    told = await context.store.read(
        lambda rows: rows.get(INPUT, str(ended.terminal_message_id))
    )
    assert (told is None) is stopped
    assert await context.store.read(calls_left_by_code) == ()
    await context.close()


async def test_a_work_item_stops_waiting_for_a_call_that_ended(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    call = await context.calls(await context.runs("code"), "files.list", {})
    waits = WorkWait(kind=WorkWaitKind.OPERATION, target_id=str(call.operation_id))
    await context.store.step(lambda tx: tx.put(work_item("plan", waiting_for=waits)))
    await context.breaks(call)
    held = await context.store.read(lambda rows: rows.get(WORK_ITEM, "plan"))
    assert held is not None and held.waiting_for is None
    await context.close()


@pytest.mark.parametrize(
    ("phase", "asks", "outcome"),
    [
        (OperationPhase.REQUEST_COMMITTED, False, OperationOutcome.CANCELLED),
        (OperationPhase.REQUEST_COMMITTED, True, None),
        (OperationPhase.EXECUTING, False, OperationOutcome.OUTCOME_UNKNOWN),
    ],
)
async def test_a_stopped_host_leaves_no_call_undecided(
    tmp_path: Path,
    phase: OperationPhase,
    asks: bool,
    outcome: OperationOutcome | None,
) -> None:
    """Only a call that waits for a person, and so never started, stays open."""

    context = await open_lived_context(tmp_path / "domain.db")
    call = await context.calls(
        await context.runs("code"), "email.send", {}, phase=phase
    )
    if asks:
        await context.asks(call, MessageId("card"))
    held = await context.call(call.operation_id)
    command = settle_interrupted_operation(
        held, occurred_at=OccurredAt(context.time)
    ).command
    assert (command is None) is (outcome is None)
    if command is not None:
        await context.happens(command.name, command.data)
    assert (await context.call(call.operation_id)).outcome is outcome
    await context.close()
