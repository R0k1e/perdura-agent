"""The two operator reports, read from the rows a conversation left."""

from collections.abc import Iterable
from pathlib import Path

import pytest
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    RECORD_EXTERNAL_EVENT_FIRE,
    FireEventTimer,
    FireOrdinal,
    RecordExternalEventFire,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    WebhookEventSource,
    WebhookEventValue,
)
from perdura.infra.diagnostics.message_log_access import (
    DiagnosticsMessageRecord,
    SqliteDiagnosticsMessageLogReader,
)
from perdura.kernel.context.code_run_definitions import INFERENCE_ENDED, InferenceEnded
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    inference_turn_public_id,
)
from perdura.kernel.context.context_sections import (
    ContextEdit,
    ContextEditEntry,
    ContextEntryRead,
    ContextSegmentEdit,
)
from perdura.kernel.context.events.commands import derive_event_schedule_id
from perdura.kernel.context.maintenance_report import (
    MaintenanceRun,
    maintenance_runs,
    maintenance_settlements,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INFERENCE, TURN
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.context.wake_ledger import (
    LoggedMessage,
    WakeLedger,
    summarize_wakes,
    wake_ledger,
    wake_message_ids,
)
from perdura.kernel.execution.usage import RecordedRequest, turn_calls
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

pytestmark = pytest.mark.anyio


def _requests(rows: ContextRows) -> Iterable[RecordedRequest]:
    return tuple(
        RecordedRequest(
            inference_turn_public_id(turn), float(turn.completed_at), turn_calls(turn)
        )
        for turn in rows.all(TURN)
    )


def _wakes(path: Path, *, since: float | None = None) -> WakeLedger:
    return SqliteDiagnosticsMessageLogReader(path).read_beside_messages(
        wake_message_ids,
        lambda rows, logged: wake_ledger(
            rows,
            {
                key: LoggedMessage(item.message_name, item.data)
                for key, item in logged.items()
            },
            _requests(rows),
            since=since,
        ),
    )


def _maintenances(path: Path) -> tuple[MaintenanceRun, ...]:
    def asked(
        rows: ContextRows, logged: dict[MessageId, DiagnosticsMessageRecord]
    ) -> tuple[MaintenanceRun, ...]:
        effects = {
            key: effect
            for key, item in logged.items()
            if item.message_name == INFERENCE_ENDED
            and (effect := InferenceEnded.model_validate(item.data).maintenance_effect)
        }
        # A settlement recorded without the effect is listed without its sizes.
        (unmeasured,) = maintenance_runs(rows, {})
        assert (unmeasured.phase, unmeasured.before_tokens) == ("succeeded", None)
        return maintenance_runs(rows, effects)

    return SqliteDiagnosticsMessageLogReader(path).read_beside_messages(
        maintenance_settlements, asked
    )


async def _folded(context: LivedContext, last: InferenceAdmission) -> None:
    """A Maintenance replaces the whole tail by one line that names its sources."""

    ended = await context.read(
        lambda rows: rows.get(INFERENCE, last.origin.operation_id)
    )
    assert ended is not None and ended.lifecycle is not None
    assert ended.lifecycle.terminal_message_id is not None
    maintenance = await context.maintains(ended.lifecycle.terminal_message_id)
    sections = await context.store.read(read_sections)
    staged = sections.head.maintenance
    assert staged is not None
    assert staged.tail
    claim = await context.runs("folding", maintenance, maintenance=True)
    await context.ends(
        claim,
        edit=ContextEdit(
            version=sections.head.version,
            history=ContextSegmentEdit(
                entries=(
                    ContextEditEntry(
                        kind="history", text="Invoices.", sources=("background",)
                    ),
                )
            ),
            tail=ContextSegmentEdit(
                base=tuple(
                    ContextEntryRead(id=entry.id, digest=entry.digest())
                    for entry in staged.tail
                )
            ),
        ),
    )
    await context.concludes(maintenance, "Maintained.", turn=1)


async def test_the_reports_name_what_woke_and_what_it_led_to(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    context = await open_lived_context(path)
    first = await context.answers(await context.hears("Check the invoices"))
    background = await context.runs("background", first, code="x = " + "1" * 3000)
    await context.concludes(first, "Started.", turn=1)
    settled = await context.ends(background, awaited=False, value_excerpt="ready")
    second = await context.goes_on(settled)
    await context.concludes(second, "Reported.")
    third = await context.answers(await context.hears("Thanks"))
    await context.concludes(third, "Nothing to do.")
    await _folded(context, third)
    fourth = await context.answers(await context.hears("What did we say?"))
    asks = await context.runs("asking", fourth)
    await context.returns(
        await context.calls(
            asks,
            ContextHostOperation.HISTORY.value,
            {"context_id": str(context.store.context_id), "refs": ["background"]},
        ),
        {"items": [{"ref": "background"}]},
    )
    await context.ends(asks)
    await context.concludes(fourth, "Read.", turn=1)

    ledger = _wakes(path)
    assert [entry.reasons for entry in ledger.rows] == [
        ("message",),
        ("code_run_settled",),
        ("message",),
        ("maintenance_due",),
        ("message",),
    ]
    assert [entry.empty for entry in ledger.rows] == [False, True, True, False, False]
    assert [entry.model_calls for entry in ledger.rows] == [2, 1, 1, 2, 2]
    assert ledger.rows[3].context_edits == 1
    summary = summarize_wakes((ledger,))
    # The background result's Inference counts for the message that began it.
    assert summary.events_by_category == {"user_message": 3}
    assert summary.model_calls_per_event == pytest.approx(2)
    assert summary.max_model_calls_per_event == 3
    assert summary.model_calls_without_event == 2

    # A window that begins later still knows which message the work was for.
    later = _wakes(path, since=float(second.admitted_at))
    assert len(later.rows) == 4
    assert later.calls_for_earlier_events == 1

    (run,) = _maintenances(path)
    assert run.inference_id != OperationId("")
    assert run.before_tokens is not None
    assert run.after_tokens is not None
    assert run.before_tokens > run.after_tokens
    assert run.folded_refs
    assert (run.read_back_calls, run.read_back_refs) == (1, 1)
    assert run.read_back_share == pytest.approx(1 / run.folded_refs)
    await context.close()


async def test_every_timer_that_wakes_an_agent_counts_as_a_timer(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    context = await open_lived_context(path)
    fired_at = OccurredAt(1_000_000.0)
    for name, source in (
        ("every", TimerEverySource(seconds=60)),
        ("at", TimerAtSource(fire_at=100.0)),
        ("cron", TimerCronSource(cron_expr="* * * * *")),
    ):
        await register(context.store, name, source)
        await context.store.run(
            EVENT_COMMANDS,
            FIRE_EVENT_TIMER,
            FireEventTimer(
                schedule_id=derive_event_schedule_id(
                    SubscriptionId(name), FireOrdinal(1)
                ),
                fired_at=fired_at,
                schedule_message_id=MessageId(f"{name}-schedule"),
                event_message_id=MessageId(f"{name}-fired"),
                next_schedule_message_id=None
                if name == "at"
                else MessageId(f"{name}-next"),
            ),
            command_id=f"fire-{name}",
        )
    await register(context.store, "hook", WebhookEventSource(endpoint_id="hook"))
    await context.store.run(
        EVENT_COMMANDS,
        RECORD_EXTERNAL_EVENT_FIRE,
        RecordExternalEventFire(
            subscription_id=SubscriptionId("hook"),
            source=WebhookEventValue(
                endpoint_id="hook",
                event_name="push",
                headers=(),
                payload={},
                occurred_at=fired_at,
            ),
            event_message_id=MessageId("hook-fired"),
            occurred_at=fired_at,
        ),
        command_id="fire-hook",
    )
    for name in ("every", "at", "cron", "hook"):
        woken = await context.goes_on(MessageId(f"{name}-fired"))
        await context.concludes(woken, "Seen.")

    summary = summarize_wakes((_wakes(path),))
    assert summary.events_by_category == {"timer": 3, "subscription_event": 1}
    await context.close()
