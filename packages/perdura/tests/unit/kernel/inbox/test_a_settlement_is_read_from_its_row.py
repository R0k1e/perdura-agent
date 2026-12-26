"""An input that says code ended holds only which CodeRun; its rows say how."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.file_read_capture import (
    FILE_READ_OP_OPEN_READ,
    CapturedFileRead,
)
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.notice.data_plane_observation import AgentDataPlaneHandleObservation
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    FIRE_EVENT_TIMER,
    CancelEventSubscription,
    EventFunctionAction,
    EventSubscriptionStatus,
    FireEventTimer,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.tool.specification import (
    HandleLifecycleKind,
    HandleStateResult,
    ReferenceState,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.events.firing_rows import startable_firings
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT, INPUT, SUBSCRIPTION
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.inbox.said_rows import InputReader, what_input_says
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

pytestmark = pytest.mark.anyio

_READER = InputReader(
    handles=tuple(
        AgentDataPlaneHandleObservation(
            public_path=path,
            handle_type="EventSubscriptionHandle",
            lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
            state=HandleStateResult(
                kind="EventSubscriptionHandle",
                identity={"subscription_id": subscription_id},
                reference=ReferenceState.PRESENT,
                summary="",
            ),
        )
        for path, subscription_id in (
            ("other", "another"),
            ("watches['door']", "timer"),
        )
    )
)
_FILES = CapturedFileOperations(
    writes=(
        CapturedFileWrite(
            operation_id=OperationId("write"),
            op_name=FILE_WRITE_OP_OPEN_WRITE,
            path="/work/report.txt",
            before_status=WriteContentCaptureStatus.ABSENT,
            after_status=WriteContentCaptureStatus.CAPTURED,
            after_text="new",
            after_sha256="b" * 64,
        ),
    ),
    reads=(
        CapturedFileRead(
            operation_id=OperationId("read"),
            op_name=FILE_READ_OP_OPEN_READ,
            path="/work/config.yaml",
            content_hash="a" * 64,
            byte_size=12,
        ),
    ),
)


@pytest.mark.parametrize("outcome", [CodeRunOutcome.SUCCEEDED, CodeRunOutcome.FAILED])
async def test_the_model_reads_how_code_ended_and_which_files_it_read(
    tmp_path: Path, outcome: CodeRunOutcome
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        claim = await context.runs("code")
        # A call of the same code is no file it reported.
        await context.calls(claim, "shell.external", {"command": "make"})
        settled = await context.ends(
            claim,
            outcome=outcome,
            awaited=False,
            reads=(SourceRead(source="/work/notes.md"),),
            captured_files=_FILES,
            stdout_tail="done\n",
        )
        ((stored, said),) = await context.store.read(
            lambda rows: [
                (entry.body, what_input_says(rows, entry).body)
                for entry in rows.where(INPUT, "unclaimed", "1")
                if entry.message_id == settled
            ]
        )
        (row,) = await context.store.read(lambda rows: rows.all(CODE_RUN_SETTLEMENT))
    finally:
        await context.close()

    assert stored == {"code_run_id": "code"}
    assert said == {
        **row.model_dump(mode="json"),
        "source_reads": {
            "operation_id": "code:read",
            "reads": [{"source": "/work/notes.md"}],
        },
        "captured_files": _FILES.model_dump(mode="json"),
    }
    assert said["stdout_tail"] == "done\n"


async def _fires(
    context: LivedContext,
    timer: SubscriptionId,
    name: str,
    outcome: CodeRunOutcome,
    *,
    call: str | None = None,
) -> MessageId:
    """The timer fires, and the code of that firing runs and ends."""

    held = await context.store.read(lambda rows: rows.get(SUBSCRIPTION, str(timer)))
    assert held is not None and held.due_at is not None
    await context.store.run(
        EVENT_COMMANDS,
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=held.schedule_id,
            fired_at=held.due_at,
            event_message_id=MessageId(name),
        ),
        command_id=name,
    )
    ((firing, _record),) = await context.store.read(
        lambda rows: startable_firings(rows, limit=9)
    )
    claim = await context.runs(
        str(firing.code_run_id),
        code=None,
        event_action=firing.action,
        subscription_id=timer,
        notify="always",
    )
    if call is not None:
        await context.calls(claim, call, {})
    return await context.ends(claim, outcome=outcome, awaited=False)


async def _told(context: LivedContext, settled: MessageId) -> dict[str, object]:
    entry = await context.store.read(lambda rows: rows.get(INPUT, str(settled)))
    assert entry is not None
    said = await context.store.read(lambda rows: what_input_says(rows, entry, _READER))
    assert isinstance(said.body, dict)
    return dict(said.body)


@pytest.mark.parametrize(
    ("outcome", "call", "status"),
    [
        (CodeRunOutcome.SUCCEEDED, None, EventSubscriptionStatus.EXHAUSTED),
        (CodeRunOutcome.FAILED, None, EventSubscriptionStatus.EXHAUSTED),
        # Its effect is unknown, so the run also pauses the subscription.
        (CodeRunOutcome.INTERRUPTED, "mail.send", EventSubscriptionStatus.PAUSED),
    ],
)
async def test_the_run_of_the_last_firing_says_the_subscription_ended(
    tmp_path: Path,
    outcome: CodeRunOutcome,
    call: str | None,
    status: EventSubscriptionStatus,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        timer = await register(
            context.store,
            "timer",
            TimerEverySource(seconds=5, max_fires=2),
            action=EventFunctionAction(
                name="look", code="async def look(event):\n    pass\n"
            ),
        )
        first = await _fires(context, timer, "first", CodeRunOutcome.SUCCEEDED)
        assert "subscription_ended" not in await _told(context, first)

        last = await _fires(context, timer, "last", outcome, call=call)
        held = await context.store.read(lambda rows: rows.get(SUBSCRIPTION, str(timer)))
        assert held is not None and held.status is status
        told = await _told(context, last)
        assert told["subscription_ended"] is True
        assert (told["subscription_id"], told["subscription"]) == (
            str(timer),
            "watches['door']",
        )
        # The earlier run reads as before, though the subscription has ended.
        assert "subscription_ended" not in await _told(context, first)
    finally:
        await context.close()


async def test_a_run_of_a_cancelled_subscription_does_not_say_it_ended(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        timer = await register(
            context.store,
            "timer",
            TimerEverySource(seconds=5, max_fires=1),
            action=EventFunctionAction(
                name="look", code="async def look(event):\n    pass\n"
            ),
        )
        settled = await _fires(context, timer, "only", CodeRunOutcome.SUCCEEDED)
        await context.store.run(
            EVENT_COMMANDS,
            CANCEL_EVENT_SUBSCRIPTION,
            CancelEventSubscription(
                subscription_id=timer,
                event_message_id=MessageId("cancelled"),
                occurred_at=OccurredAt(99.0),
            ),
            command_id="cancel",
        )
        assert "subscription_ended" not in await _told(context, settled)
    finally:
        await context.close()
