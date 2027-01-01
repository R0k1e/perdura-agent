"""Work that went on after Maintenance is shown as the one request it was."""

from pathlib import Path

from helpers.context_store import SOURCE
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.histories_on_rows import Workspaces
from helpers.lived_context import LivedContext, open_lived_context
from helpers.long_context_reads import call_context
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    RecordExternalEventFire,
    WebhookEventSource,
    WebhookEventValue,
)
from perdura.app.code_run_facts import find_code_run
from perdura.app.code_run_views import code_run_view
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.app.context_receipt_projection import ReceiptCodeRunIndex
from perdura.app.receipt_rows import served_code_runs
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityCodeRun,
    DashboardWorkActivityInferenceReturned,
    DashboardWorkActivityItem,
)
from perdura.contracts.dashboard.code_runs import DashboardCodeRunWakeKind
from perdura.kernel.context.code_run_definitions import (
    END_FULL_INFERENCE,
    EndFullInference,
)
from perdura.kernel.context.code_run_state import (
    CodeRunFigures,
    InferenceAdmission,
)
from perdura.kernel.context.rows import CODE_RUN_RECORD
from perdura.kernel.run.display_name import inference_display
from perdura.primitive.identities import MessageId, OccurredAt


async def _shown(
    context: LivedContext, fact: str
) -> tuple[DashboardWorkActivityItem, ...]:
    reads = Workspaces(context.store)
    return await ContextActivityQueries(reads).receipt_facts(
        call_context(),
        context.store.context_id,
        (MessageId(fact),),
        high_water=await context.read(lambda rows: rows.position),
    )


async def _goes_on_after_full(
    context: LivedContext, inference: InferenceAdmission
) -> InferenceAdmission:
    full = MessageId(f"{inference.origin.operation_id}:full")
    await context.happens(
        END_FULL_INFERENCE,
        EndFullInference(
            context_id=context.store.context_id,
            inference_origin=inference.origin,
            reason="The request is too large",
            message_id=full,
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )
    return await context.goes_on(full)


async def _settlement(context: LivedContext, name: str) -> MessageId:
    record = await context.read(lambda rows: rows.get(CODE_RUN_RECORD, name))
    assert record is not None and record.settled_message_id is not None
    return record.settled_message_id


async def test_every_part_names_what_asked_for_the_work(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        asked = await context.hears("Plan the launch")
        first = await context.answers(asked)
        await context.ends(await context.runs("r_first", first))
        second = await _goes_on_after_full(context, first)
        third = await _goes_on_after_full(context, second)
        await context.runs("r_third", third)

        def shown(rows):
            code_run = find_code_run(rows, "r_third")
            assert code_run is not None
            return (
                ReceiptCodeRunIndex.of(
                    rows, rows.figures(CODE_RUN_RECORD, CodeRunFigures)
                ).wakers,
                code_run_view(rows, code_run).wake_kind,
            )

        wakers, kind = await context.read(shown)
        wake = first.origin.input_message_id
        assert wakers == (wake, wake)
        (row,) = await _shown(context, "r_third:submitted")
        assert isinstance(row, DashboardWorkActivityCodeRun)
        assert row.inference_wake_message_id == wake
        assert kind is DashboardCodeRunWakeKind.MESSAGE
    finally:
        await context.close()


async def test_the_work_keeps_the_title_that_opened_it(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        begun = await context.answers(await context.hears("Start"))
        claim = await context.runs("r_early", begun)
        await context.concludes(begun, turn=1)
        await context.ends(claim)
        settled = await _settlement(context, "r_early")
        record = await context.read(lambda rows: rows.get(CODE_RUN_RECORD, "r_early"))
        assert record is not None
        titled = record.model_copy(update={"title": "Compare the offers"})
        await context.store.step(lambda tx: tx.put(titled))
        first = await context.goes_on(settled)
        second = await _goes_on_after_full(context, first)
        names = await context.read(
            lambda rows: [
                inference_display(rows, part).name for part in (begun, first, second)
            ]
        )
        assert names[1] == "Compare the offers" != names[0]
        assert names[2] == names[1]
    finally:
        await context.close()


async def test_code_of_an_earlier_part_keeps_the_work_unfinished(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        first = await context.answers(await context.hears("Start"))
        claim = await context.runs("r_first", first)
        second = await _goes_on_after_full(context, first)

        await context.concludes(second)
        ended = f"{second.origin.operation_id}:ended"
        assert await _shown(context, ended) == ()
        await context.ends(claim)
        third = await context.goes_on(await _settlement(context, "r_first"))
        await context.concludes(third)
        (row,) = await _shown(context, f"{third.origin.operation_id}:ended")
        assert isinstance(row, DashboardWorkActivityInferenceReturned)
    finally:
        await context.close()


async def test_firings_stay_one_group_when_one_of_them_ran_full(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        hook = await register(
            context.store, "hook", WebhookEventSource(endpoint_id="hook")
        )
        fired = tuple(MessageId(f"fired-{ordinal}") for ordinal in range(3))
        for fact in fired:
            at = OccurredAt(context.time)
            await context.store.run(
                EVENT_COMMANDS,
                RECORD_EXTERNAL_EVENT_FIRE,
                RecordExternalEventFire(
                    subscription_id=hook,
                    source=WebhookEventValue(
                        endpoint_id="hook",
                        event_name="push",
                        headers=(),
                        payload={},
                        occurred_at=at,
                    ),
                    event_message_id=fact,
                    occurred_at=at,
                ),
                command_id=str(fact),
            )
            inference = await context.goes_on(fact)
            await context.ends(await context.runs(f"r_{fact}", inference))
            if fact == fired[1]:
                inference = await _goes_on_after_full(context, inference)
                await context.ends(await context.runs("r_split", inference))
            await context.concludes(inference, turn=1)
        served = await context.read(
            lambda rows: served_code_runs(rows, work_item_id=None, stopped=False)
        )
        assert served.firing_ids == (fired[0], fired[2])
        assert served.event_fire_counts == ((fired[0], 2),)
    finally:
        await context.close()
