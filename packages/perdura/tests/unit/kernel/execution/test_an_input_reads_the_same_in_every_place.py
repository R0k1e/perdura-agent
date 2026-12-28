"""What an input says does not depend on its place among the inputs."""

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from helpers.context_store import CONTEXT, SOURCE
from helpers.damaged_rows import damaged_store_rows
from helpers.event_rows import register
from helpers.lived_context import LivedContext, open_lived_context
from helpers.work_rows import work_item
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    FireEventTimer,
    FireOrdinal,
    SubscriptionId,
    TimerEverySource,
)
from perdura.kernel.context.code_run_definitions import (
    END_FULL_INFERENCE,
    REMIND_CODE_RUN,
    EndFullInference,
    RemindCodeRun,
)
from perdura.kernel.context.code_run_primitives import CodeDecisionRequest
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunStillRunning,
    InferenceAdmission,
    InferenceExecution,
)
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.delegation import (
    REMIND_IDLE_WORK,
    RemindIdleWork,
    WorkIdleReminded,
)
from perdura.kernel.context.events.commands import (
    RECORD_MISSED_EVENT_TIMER,
    RecordMissedEventTimer,
)
from perdura.kernel.context.events.models import derive_event_schedule_id
from perdura.kernel.context.rows import INPUT
from perdura.kernel.execution.inference_prompt import render_inference_prompt
from perdura.kernel.inbox.lost_input_notice import (
    NOTICE_LOST_INPUT,
    NoticeLostInput,
    notice_command_id,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import MessageId, OccurredAt

pytestmark = pytest.mark.anyio

_TICK = SubscriptionId("tick")


async def _message(context: LivedContext) -> MessageId:
    return await context.hears("Look at the report")


async def _left_code(context: LivedContext) -> CodeRunClaim:
    """Code that goes on after the Inference that started it."""

    first = await context.answers(await context.hears("Start it"))
    claim = await context.runs("r_early", first)
    await context.concludes(first, turn=1)
    return claim


async def _ended_code(context: LivedContext) -> MessageId:
    return await context.ends(await _left_code(context))


async def _failed_code(context: LivedContext) -> MessageId:
    claim = await _left_code(context)
    await context.breaks(await context.calls(claim, "http.fetch", {}))
    return await context.ends(claim, outcome=CodeRunOutcome.FAILED)


async def _undecided_code(context: LivedContext) -> MessageId:
    return await context.ends(
        await _left_code(context),
        outcome=CodeRunOutcome.NEEDS_DECISION,
        decision=CodeDecisionRequest(reason="Pick a revision"),
    )


async def _running_code(context: LivedContext) -> MessageId:
    first = await context.answers(await context.hears("Start it"))
    claim = await context.runs("r_early", first, progress_reminder_seconds=60.0)
    await context.concludes(first, turn=1)
    reminded = MessageId("reminded")
    await context.happens(
        REMIND_CODE_RUN,
        RemindCodeRun(
            reminder=CodeRunStillRunning(
                code_run_id=claim.code_run_id,
                context_id=claim.context_id,
                claim_id=claim.claim_id,
                ordinal=1,
                elapsed_seconds=60.0,
            ),
            message_id=reminded,
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )
    return reminded


async def _refused_call(context: LivedContext) -> MessageId:
    """The end of a call that waited for its approval longer than its code."""

    claim = await _left_code(context)
    call = await context.calls(
        claim, "shell.external", {}, phase=OperationPhase.REQUEST_COMMITTED
    )
    await context.asks(call, MessageId("card"))
    await context.ends(claim)
    ended = (await context.breaks(call)).terminal_message_id
    assert ended is not None
    return ended


async def _new_instructions(context: LivedContext) -> MessageId:
    await context.is_told("Watch the door")
    before = {entry.message_id for entry in await context.store.read(_inputs)}
    await context.is_told("Watch the window")
    (told,) = (
        entry.message_id
        for entry in await context.store.read(_inputs)
        if entry.message_id not in before
    )
    return told


def _inputs(rows):
    return rows.all(INPUT)


async def _full(context: LivedContext) -> MessageId:
    first, second = await context.hears("first"), await context.hears("second")
    inference = await context.answers(first, claims=(second,))
    await context.ends(await context.runs("r_first", inference))
    full = MessageId("full")
    await context.happens(
        END_FULL_INFERENCE,
        EndFullInference(
            context_id=CONTEXT,
            inference_origin=inference.origin,
            reason="The request is too large",
            message_id=full,
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )
    return full


async def _firing(context: LivedContext) -> MessageId:
    await register(context.store, str(_TICK), TimerEverySource(seconds=10))
    fired = MessageId("fired")
    await context.happens(
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=derive_event_schedule_id(_TICK, FireOrdinal(1)),
            fired_at=OccurredAt(200.0),
            event_message_id=fired,
        ),
    )
    return fired


async def _missed_firings(context: LivedContext) -> MessageId:
    await register(context.store, str(_TICK), TimerEverySource(seconds=10))
    missed = MessageId("missed")
    await context.happens(
        RECORD_MISSED_EVENT_TIMER,
        RecordMissedEventTimer(
            schedule_id=derive_event_schedule_id(_TICK, FireOrdinal(1)),
            observed_at=OccurredAt(500.0),
            missed_message_id=missed,
        ),
    )
    return missed


async def _idle_with_work(context: LivedContext) -> MessageId:
    item = work_item("plan")
    await context.store.step(lambda tx: tx.put(item))
    inference = await context.answers(await context.hears("Plan it"))
    await context.concludes(inference)
    reminded = MessageId("idle")
    await context.happens(
        REMIND_IDLE_WORK,
        RemindIdleWork(
            reminder=WorkIdleReminded(
                context_id=CONTEXT,
                after_inference_id=inference.origin.operation_id,
                open_work_item_ids=(item.work_item_id,),
            ),
            message_id=reminded,
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )
    return reminded


async def _lost_message(context: LivedContext) -> MessageId:
    lost = await context.hears("Look at the plan")
    with damaged_store_rows(context.store.log.path, INPUT.name, keys=(lost,)):
        await context.happens(
            NOTICE_LOST_INPUT,
            NoticeLostInput(
                context_id=CONTEXT,
                input_id=lost,
                occurred_at=OccurredAt(context.time),
                source=SOURCE,
            ),
        )
    # Only the notice is left to tell of.
    await context.store.step(lambda tx: tx.discard(INPUT, lost))
    return derive_message_id(notice_command_id(CONTEXT, lost), 0)


_KINDS: dict[str, tuple[Callable[[LivedContext], Awaitable[MessageId]], str]] = {
    # How each kind of input comes, and what its item is called. The opening is
    # no Inbox input, so nothing claims it beside another one.
    "message": (_message, "message_id"),
    "ended code": (_ended_code, "code_run_settled"),
    "failed code": (_failed_code, "recent_operations"),
    "undecided code": (_undecided_code, "code_decision"),
    "running code": (_running_code, "input"),
    "refused call": (_refused_call, "call_settled"),
    "new instructions": (_new_instructions, "instructions_revision"),
    "full context": (_full, "continue"),
    "firing": (_firing, "input"),
    "missed firings": (_missed_firings, "input"),
    "idle with work": (_idle_with_work, "input"),
    "lost message": (_lost_message, "input"),
}


async def _read(context: LivedContext, admission: InferenceAdmission) -> dict[str, Any]:
    rendered = await context.store.read(
        lambda rows: render_inference_prompt(
            rows,
            InferenceExecution(
                admission=admission,
                configuration=kept_configuration(rows, admission.configuration_ref),
            ),
            admission.origin,
        )
    )
    segments = rendered.snapshot.context_segments
    assert segments is not None
    line = segments.volatile.split("[Input]\n", 1)[1].splitlines()[0]
    return json.loads(line)


@pytest.mark.parametrize("kind", _KINDS)
async def test_an_input_says_the_same_first_and_beside(
    tmp_path: Path, kind: str
) -> None:
    comes, named = _KINDS[kind]
    alone = await open_lived_context(tmp_path / "alone.db", context_id=CONTEXT)
    try:
        first = await _read(alone, await alone.goes_on(await comes(alone)))
    finally:
        await alone.close()
    together = await open_lived_context(tmp_path / "together.db", context_id=CONTEXT)
    try:
        arrived = await comes(together)
        message = await together.hears("Something else")
        read = await _read(together, await together.answers(message, claims=(arrived,)))
    finally:
        await together.close()
    assert read["message_id"] == message
    assert named in first
    if kind in ("message", "full context"):
        assert first.pop("channel_id") == read["channel_id"]
    assert read["claimed"] == [first]
