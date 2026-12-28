"""A trigger that is stored damaged, or needs a damaged row, stops only itself.

Three triggers fire once each; one row of the first is damaged. What the Host
does with them is tested in `test_a_damaged_trigger_pauses_only_itself`.
"""

from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.damaged_rows import damaged_store_rows
from helpers.event_rows import EVENT_COMMANDS, register
from helpers.lived_context import CONTEXT_COMMANDS
from helpers.python_values import encoded_python_value
from helpers.stored_context import StoredContext, all_files_heard
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    RECORD_EXTERNAL_EVENT_FIRE,
    RESUME_EVENT_SUBSCRIPTION,
    UPDATE_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventActivityKind,
    EventFunctionAction,
    EventSubscription,
    RecordExternalEventFire,
    ResumeEventSubscription,
    SubscriptionHoldReason,
    SubscriptionId,
    UpdateEventSubscription,
    WebhookEventSource,
    WebhookEventValue,
)
from perdura.app.application_boundary import ConflictBoundaryError, MutationCallContext
from perdura.app.event_use_cases import EventUseCases
from perdura.kernel.context.code_run_commands import CODE_RUN_COMMANDS
from perdura.kernel.context.code_run_definitions import (
    CANCEL_CODE_RUN,
    CLAIM_CODE_RUN,
    SUBMIT_CODE_RUN,
    CancelCodeRun,
    ClaimCodeRun,
    CodeRunCancelRequested,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunSubmission,
    UnreadableRow,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.firing_rows import (
    WaitingFiring,
    startable_firings,
    subscription_row,
)
from perdura.kernel.context.events.models import event_action_id
from perdura.kernel.context.events.occurrences import (
    EventFiringDispatchRefused,
    EventOccurrence,
)
from perdura.kernel.context.events.registration import subscription_list_row
from perdura.kernel.context.idle_rows import work_at_hand
from perdura.kernel.context.observation_rows import active_agent_subscriptions
from perdura.kernel.context.rows import EVENT_ACTION, EVENT_OCCURRENCE, SUBSCRIPTION
from perdura.kernel.execution.current_state_rows import (
    StateReading,
    current_state_entries,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId, OccurredAt
from returns.result import Failure

pytestmark = pytest.mark.anyio

_DAMAGED, *_SOUND = (SubscriptionId(name) for name in ("first", "second", "third"))
_FIRED = MessageId("first-fired")
_ACTION = {
    name: EventFunctionAction(name="look", code=f"async def look(event):\n    {name}\n")
    for name in ("first", "second", "third", "repaired")
}
_FUNCTION = event_action_id(_ACTION["first"])


async def _fire(store: ContextStore, name: str, message_id: str) -> None:
    await store.run(
        EVENT_COMMANDS,
        RECORD_EXTERNAL_EVENT_FIRE,
        RecordExternalEventFire(
            subscription_id=SubscriptionId(name),
            source=WebhookEventValue(
                endpoint_id="hook",
                event_name="push",
                headers=(),
                payload={},
                occurred_at=OccurredAt(20.0),
            ),
            event_message_id=MessageId(message_id),
            occurred_at=OccurredAt(20.0),
        ),
        command_id=message_id,
    )


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[ContextStore]:
    store = await open_context_store(tmp_path / "domain.db")
    for name in ("first", "second", "third"):
        source = WebhookEventSource(endpoint_id="hook")
        await register(store, name, source, action=_ACTION[name])
        await _fire(store, name, f"{name}-fired")
    yield store
    await store.log.close()


async def _loses_its_function(store: ContextStore) -> None:
    await store.step(lambda tx: tx.delete(tx.get(EVENT_ACTION, _FUNCTION)))


def _damage(tmp_path: Path, kind: str, key: str) -> AbstractContextManager[None]:
    return damaged_store_rows(tmp_path / "domain.db", kind, keys=(key,))


async def _submit(
    store: ContextStore, submission: CodeRunSubmission, at: float = 21.0
) -> None:
    name = str(submission.code_run_id)
    await store.run(
        CODE_RUN_COMMANDS,
        SUBMIT_CODE_RUN,
        SubmitCodeRun(
            message_id=MessageId(f"{name}-submitted-{at}"),
            occurred_at=OccurredAt(at),
            source=SOURCE,
            submission=submission,
        ),
        command_id=f"submit-{name}-{at}",
    )


def _firing_code(firing: EventOccurrence) -> CodeRunSubmission:
    return CodeRunSubmission(
        code_run_id=firing.code_run_id,
        context_id=CONTEXT,
        event_action=firing.action,
        inputs=CodeRuntimePreparation(args=encoded_python_value({})),
        subscription_id=firing.subscription_id,
    )


def _pause(name: str, kind: str, key: str) -> CodeRunSubmission:
    """What the Host submits for a trigger that needs this damaged row."""

    return CodeRunSubmission(
        code_run_id=CodeRunId(name),
        context_id=CONTEXT,
        canonical_code="raise RuntimeError('damaged')",
        inputs=CodeRuntimePreparation(args=encoded_python_value({})),
        subscription_id=_DAMAGED,
        unreadable=UnreadableRow(kind=kind, key=key),
    )


async def _startable(store: ContextStore) -> tuple[WaitingFiring, ...]:
    return await store.read(lambda rows: startable_firings(rows, limit=9))


async def _replace_function(store: ContextStore) -> None:
    record = await store.read(lambda rows: subscription_row(rows, _DAMAGED))
    whole = {**dict(record.subscription), "action": _ACTION["repaired"]}
    await store.run(
        EVENT_COMMANDS,
        UPDATE_EVENT_SUBSCRIPTION,
        UpdateEventSubscription(
            subscription=EventSubscription.model_validate(whole),
            event_message_id=MessageId("replaced"),
            occurred_at=OccurredAt(30.0),
        ),
        command_id="replace",
    )


async def _cancel(store: ContextStore) -> None:
    await store.run(
        EVENT_COMMANDS,
        CANCEL_EVENT_SUBSCRIPTION,
        CancelEventSubscription(
            subscription_id=_DAMAGED,
            event_message_id=MessageId("cancelled"),
            occurred_at=OccurredAt(31.0),
        ),
        command_id="cancel",
    )


async def _resume(store: ContextStore) -> None:
    await store.run(
        EVENT_COMMANDS,
        RESUME_EVENT_SUBSCRIPTION,
        ResumeEventSubscription(
            subscription_id=_DAMAGED,
            event_message_id=MessageId("resumed"),
            occurred_at=OccurredAt(32.0),
        ),
        command_id="resume",
    )


async def test_a_damaged_firing_waits_in_its_place_and_names_its_trigger(
    store: ContextStore, tmp_path: Path
) -> None:
    with _damage(tmp_path, EVENT_OCCURRENCE.name, str(_FIRED)):
        damaged, *sound = await _startable(store)
        assert isinstance(damaged.firing, StoredRowInvalid)
        assert damaged.firing.key == str(_FIRED)
        assert damaged.record.subscription.subscription_id == _DAMAGED
        assert [
            one.firing.subscription_id
            for one in sound
            if isinstance(one.firing, EventOccurrence)
        ] == _SOUND
        await _submit(store, _pause("pause", EVENT_OCCURRENCE.name, str(_FIRED)))
        assert await _startable(store) == tuple(sound)
        # Neither a new function nor the end of the trigger reads the damaged row.
        await _replace_function(store)
        assert (await _startable(store))[0].record.subscription.action != _FUNCTION
        await _cancel(store)
        assert await _startable(store) == tuple(sound)
    # Repaired after its trigger ended, it still does not run.
    assert await _startable(store) == tuple(sound)


@pytest.mark.parametrize("repair", ("row", "function"))
async def test_what_waited_runs_once_after_a_repair(
    store: ContextStore, tmp_path: Path, repair: str
) -> None:
    with _damage(tmp_path, EVENT_ACTION.name, _FUNCTION):
        await _submit(store, _pause("pause", EVENT_ACTION.name, _FUNCTION))
        record = await store.read(lambda rows: subscription_row(rows, _DAMAGED))
        assert record.hold is SubscriptionHoldReason.RECORD_UNREADABLE
        assert len(await _startable(store)) == 2
        if repair == "function":
            await _replace_function(store)
    if repair == "row":
        await _resume(store)
    firing = (await _startable(store))[0].firing
    assert isinstance(firing, EventOccurrence)
    assert firing.message_id == _FIRED
    ran = _ACTION["first" if repair == "row" else "repaired"]
    assert firing.action == event_action_id(ran)
    await _submit(store, _firing_code(firing))
    assert len(await _startable(store)) == 2


async def _submits_its_firing(store: ContextStore, at: float) -> CodeRunId:
    firing = (await _startable(store))[0].firing
    assert isinstance(firing, EventOccurrence)
    assert firing.message_id == _FIRED
    # Another command than the one before: the firing waited again since.
    await _submit(store, _firing_code(firing), at)
    return firing.code_run_id


async def test_submitted_code_that_has_not_begun_waits_again(
    store: ContextStore, tmp_path: Path
) -> None:
    submitted = await _submits_its_firing(store, 21.0)
    await _fire(store, "first", "first-again")
    with _damage(tmp_path, EVENT_ACTION.name, _FUNCTION):
        await _submit(store, _pause("pause", EVENT_ACTION.name, _FUNCTION))
        record = await store.read(lambda rows: subscription_row(rows, _DAMAGED))
        assert record.hold is SubscriptionHoldReason.RECORD_UNREADABLE
        # The next reader has nothing left to tell.
        with pytest.raises(EventFiringDispatchRefused):
            await _submit(store, _pause("again", EVENT_ACTION.name, _FUNCTION))
    await _resume(store)
    waiting = [
        one.firing.message_id
        for one in await _startable(store)
        if isinstance(one.firing, EventOccurrence)
        and one.firing.subscription_id == _DAMAGED
    ]
    assert waiting == [_FIRED]
    assert await _submits_its_firing(store, 33.0) == submitted
    later = await store.read(lambda rows: rows.get(EVENT_OCCURRENCE, "first-again"))
    assert later is not None and later.waits
    with pytest.raises(EventFiringDispatchRefused):
        await _submit(store, _firing_code(later), 34.0)


@pytest.mark.parametrize("change", ("begun", "asked to stop"))
async def test_code_that_began_or_was_asked_to_stop_does_not_wait_again(
    store: ContextStore, tmp_path: Path, change: str
) -> None:
    code_run = await _submits_its_firing(store, 21.0)
    stated = {
        "message_id": MessageId("changed"),
        "occurred_at": OccurredAt(22.0),
        "source": SOURCE,
    }
    if change == "begun":
        claim = CodeRunClaim(
            code_run_id=code_run,
            context_id=CONTEXT,
            claim_id=MessageId("changed"),
            goal_revision=0,
        )
        name, data = CLAIM_CODE_RUN, ClaimCodeRun(claim=claim, **stated)
    else:
        cancellation = CodeRunCancelRequested(
            code_run_id=code_run, context_id=CONTEXT, reason="Not needed"
        )
        name, data = CANCEL_CODE_RUN, CancelCodeRun(cancellation=cancellation, **stated)
    await store.run(dict(CONTEXT_COMMANDS), name, data, command_id="change")
    with _damage(tmp_path, EVENT_ACTION.name, _FUNCTION):
        await _submit(store, _pause("pause", EVENT_ACTION.name, _FUNCTION))
        firing = await store.read(lambda rows: rows.get(EVENT_OCCURRENCE, str(_FIRED)))
        assert firing is not None and not firing.waits


@pytest.mark.parametrize("overtaken_by", ("function", "cancel", "pause"))
async def test_a_change_between_the_read_and_the_commit_refuses_what_was_read(
    store: ContextStore, overtaken_by: str
) -> None:
    firing = (await _startable(store))[0].firing
    assert isinstance(firing, EventOccurrence)
    damaged = _pause("late", EVENT_ACTION.name, _FUNCTION)
    if overtaken_by == "function":
        await _replace_function(store)
    elif overtaken_by == "cancel":
        await _cancel(store)
    else:
        await _submit(store, _pause("pause", EVENT_ACTION.name, _FUNCTION))
    before = await store.everything()
    for submission in (_firing_code(firing), damaged):
        with pytest.raises(EventFiringDispatchRefused):
            await _submit(store, submission)
    assert await store.everything() == before


async def test_code_of_another_function_does_not_run_a_firing(
    store: ContextStore,
) -> None:
    await _submit(store, _pause("pause", EVENT_ACTION.name, _FUNCTION))
    firing = await store.read(lambda rows: rows.get(EVENT_OCCURRENCE, str(_FIRED)))
    assert firing is not None
    # The firing still waits, and now for the function that replaced its own.
    await _replace_function(store)
    with pytest.raises(EventFiringDispatchRefused):
        await _submit(store, _firing_code(firing))
    handed_over = (await _startable(store))[0].firing
    assert isinstance(handed_over, EventOccurrence)
    await _submit(store, _firing_code(handed_over))


@pytest.mark.parametrize("damage", ("damaged", "missing"))
async def test_every_list_shows_the_others_and_marks_the_damaged_one(
    store: ContextStore, tmp_path: Path, damage: str
) -> None:
    if damage == "missing":
        await _loses_its_function(store)
    harmed = (
        nullcontext()
        if damage == "missing"
        else _damage(tmp_path, EVENT_ACTION.name, _FUNCTION)
    )
    events = EventUseCases(
        StoredContext(store, commands=EVENT_COMMANDS, time=40.0),
        public_base_url="http://localhost",
        unheard_files=all_files_heard,
    )
    with harmed, _damage(tmp_path, EVENT_OCCURRENCE.name, str(_FIRED)):
        listed = {
            row.event_id: row
            for row in (await events.list_events(cast("Any", None), CONTEXT)).unwrap()
        }
        unreadable = listed[_DAMAGED].unreadable
        assert unreadable is not None
        assert (unreadable.kind, unreadable.key) == (EVENT_ACTION.name, _FUNCTION)
        assert listed[_DAMAGED].action is None
        assert all(
            listed[name].unreadable is None and listed[name].action for name in _SOUND
        )

        for limits in ({}, {"limit": 9}, {"since": 1.0, "until": 50.0}):
            activity = (
                await events.list_event_activity(
                    cast("Any", None), CONTEXT, **cast("Any", limits)
                )
            ).unwrap()
            assert [(row.event_id, row.kind) for row in activity] == [
                (SubscriptionId("third"), EventActivityKind.FIRED),
                (SubscriptionId("second"), EventActivityKind.FIRED),
                (_DAMAGED, EventActivityKind.UNREADABLE),
            ], limits

        rows = await store.read(
            lambda rows: [
                subscription_list_row(rows, record) for record in rows.all(SUBSCRIPTION)
            ]
        )
        assert [_FUNCTION in str(row.get("unreadable")) for row in rows] == [
            True,
            False,
            False,
        ]
        observed = await store.read(active_agent_subscriptions)
        assert [row.action is None for row in observed] == [True, False, False]
        assert _FUNCTION in str(observed[0].unreadable)


async def test_a_damaged_subscription_stops_only_itself(
    store: ContextStore, tmp_path: Path
) -> None:
    context = StoredContext(store, commands=EVENT_COMMANDS, time=40.0)
    events = EventUseCases(
        context, public_base_url="http://localhost", unheard_files=all_files_heard
    )
    call = cast("Any", None)

    def request(key: str) -> MutationCallContext:
        return cast(
            "MutationCallContext", SimpleNamespace(call=None, idempotency_key=key)
        )

    def fired(rows: RowReader) -> int:
        return rows.count(EVENT_OCCURRENCE, "subscription", str(_DAMAGED))

    with _damage(tmp_path, SUBSCRIPTION.name, str(_DAMAGED)):
        waiting = [one.firing for one in await _startable(store)]
        assert [
            one.subscription_id for one in waiting if isinstance(one, EventOccurrence)
        ] == _SOUND
        assert len(waiting) == len(_SOUND)
        observed = await store.read(active_agent_subscriptions)
        assert [row.subscription_id for row in observed] == _SOUND
        listed = (await events.list_events(call, CONTEXT)).unwrap()
        assert [row.event_id for row in listed] == _SOUND
        [marked] = (await events.list_unreadable_events(call, CONTEXT)).unwrap()
        assert marked.event_id == _DAMAGED
        assert (marked.unreadable.kind, marked.unreadable.key) == (
            SUBSCRIPTION.name,
            str(_DAMAGED),
        )
        activity = (await events.list_event_activity(call, CONTEXT)).unwrap()
        assert [row.event_id for row in activity] == [*reversed(_SOUND), _DAMAGED]
        shown = await store.read(lambda rows: current_state_entries(StateReading(rows)))
        assert [entry.id for entry in shown if str(_DAMAGED) in entry.text] == [
            f"subscription:unreadable:{_DAMAGED}"
        ]

        # A firing, a resume and a new function refuse without a change.
        before = await store.read(fired)
        with pytest.raises(ContextCommandRefused):
            await _fire(store, "first", "first-again")
        with pytest.raises(ContextCommandRefused):
            await _resume(store)
        refused = await events.resume_event(request("resume"), CONTEXT, _DAMAGED)
        assert isinstance(refused.failure(), ConflictBoundaryError)
        assert await store.read(fired) == before
        await _fire(store, "second", "second-again")

        # The person removes it, and the same request answers the same again.
        for _attempt in range(2):
            ended = await events.cancel_event(request("end"), CONTEXT, _DAMAGED)
            assert ended.unwrap().event_id == _DAMAGED
        other = await events.cancel_event(
            request("end"), CONTEXT, SubscriptionId("absent")
        )
        assert isinstance(other, Failure)
        assert (await events.list_unreadable_events(call, CONTEXT)).unwrap() == []
        # Nothing of it waits any more, and it can be registered once more.
        assert [
            item.record.subscription.subscription_id for item in await _startable(store)
        ] == _SOUND
        source = WebhookEventSource(endpoint_id="hook")
        await register(store, "first-again", source, action=_ACTION["first"])
        listed = (await events.list_events(call, CONTEXT)).unwrap()
        assert [row.event_id for row in listed] == [*_SOUND, "first-again"]


async def test_a_damaged_firing_keeps_its_context_only_while_it_may_run(
    store: ContextStore, tmp_path: Path
) -> None:
    async def change(name: str, **fields: object) -> None:
        record = await store.read(
            lambda rows: subscription_row(rows, SubscriptionId(name))
        )
        await store.step(lambda tx: tx.put(record.model_copy(update=fields)))

    async def work() -> str | None:
        return await store.read(lambda rows: work_at_hand(rows, lambda _entry: False))

    for name in _SOUND:
        firing = await store.read(
            lambda rows, name=name: rows.get(EVENT_OCCURRENCE, f"{name}-fired")
        )
        assert firing is not None
        await store.step(
            lambda tx, firing=firing: tx.put(firing.model_copy(update={"waits": False}))
        )
        await change(name, cancelled=True)
    with _damage(tmp_path, EVENT_OCCURRENCE.name, str(_FIRED)):
        # It may be repaired, and a resume of its trigger then runs it.
        await change(_DAMAGED, hold=SubscriptionHoldReason.RECORD_UNREADABLE)
        assert await work() == EVENT_OCCURRENCE.name
        await change(_DAMAGED, cancelled=True)
        assert await work() is None
