"""One Inference runs at a time, and the rows say what the next one answers."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION,
    CONVERSATION_ROWS,
    PERSON,
    agent_endpoint,
    channel_rows,
    endpoint_row,
    post,
)
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.inbox_entries import inbox_entry
from helpers.row_commands import commit
from helpers.work_rows import completes, queued_inference, work_item
from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    FileEventSource,
    SubscriptionId,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.channel_rows import channel_owner
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import MessageAddressing
from perdura.kernel.context.code_run_state import (
    INFERENCE_CONTEXT_FULL,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceContextFull,
    InferenceLifecycle,
    InferenceNote,
    InferencePhase,
    InferenceTurnRecord,
    ReleasedRunState,
)
from perdura.kernel.context.context_sections import (
    ContextSectionsHead,
    MaintenanceRequest,
)
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.delegation import (
    DELEGATION_SETTLED,
    REMIND_IDLE_WORK,
    WORK_IDLE_REMINDED,
    RemindIdleWork,
    WorkIdleReminded,
)
from perdura.kernel.context.delegation_records import Delegation
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
)
from perdura.kernel.context.flag_rows import refused_inputs
from perdura.kernel.context.idle_rows import work_at_hand
from perdura.kernel.context.lost_inferences import has_begun
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.rows import (
    DELEGATION,
    INFERENCE,
    INPUT,
    ContextTransaction,
    context_of,
)
from perdura.kernel.context.work.commands import (
    COMPLETE_WORK,
    START_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.delegation_rows import DELEGATION_COMMANDS
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.models import StartWorkItem, UpdateWorkItem
from perdura.kernel.context.work.records import WorkWait, WorkWaitKind
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.next_inference import (
    NextInference,
    StoppedAgent,
    forgotten_work,
    inference_with_what_waits,
    input_wakes_agent,
    next_inference,
    stopped_agent,
)
from perdura.kernel.inbox.wake_rows import entry_wakes
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    WorkItemId,
)
from pydantic import BaseModel

pytestmark = pytest.mark.anyio

_DEFINITIONS = context_message_registry()


def _ended(
    name: str, phase: InferencePhase = InferencePhase.SUCCEEDED, **fields: object
) -> InferenceAdmission:
    return queued_inference(
        name,
        lifecycle=InferenceLifecycle(
            phase=phase,
            terminal_message_id=MessageId(f"{name}-ended"),
            settled_at=OccurredAt(5.0),
            failure=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="No answer."),
                exit_code=1,
                agent_sentence="The model did not answer.",
            )
            if phase is InferencePhase.FAILED
            else None,
        ),
        **fields,
    )


def _full(name: str, position: int, request: str) -> InboxEntry:
    """The input that hands on the work of an Inference that ran full."""

    return inbox_entry(
        MessageId(name),
        source_context_id=CONTEXT,
        position=LogPosition(position),
        name=INFERENCE_CONTEXT_FULL,
        payload=InferenceContextFull(
            context_id=CONTEXT,
            inference_origin=_ended("first").origin,
            input_message_id=MessageId("first-input"),
            progress_chain="inference:first",
            progress_limited=False,
            maintenance_request_id=MessageId(request),
            reason="Full",
        ).model_dump(mode="json"),
    )


def _turn(name: str) -> InferenceTurnRecord:
    """What a model answered this Inference."""

    return InferenceTurnRecord(
        seq=1,
        message_id=MessageId(f"{name}-turn"),
        inference_id=OperationId(name),
        turn=0,
        completed_at=OccurredAt(2.0),
        finish_reason="stop",
        usages=(),
    )


async def _agent(path: Path, *rows: BaseModel, **context: object) -> ContextStore:
    store = await open_context_store(path / "domain.db", *CONVERSATION_ROWS, *rows)
    await _context(store, responsible_endpoint_id=AGENT, **context)
    return store


async def _context(store: ContextStore, **fields: object) -> None:
    await store.step(lambda tx: tx.put(context_of(tx).model_copy(update=fields)))


async def _says(store: ContextStore, name: str, at: float = 2.0) -> None:
    await commit(
        store, MESSAGE_COMMANDS, POST_MESSAGE, post(name, at=at), command_id=name
    )


async def _next(store: ContextStore) -> NextInference | None:
    return await store.read(lambda rows: next_inference(rows, _DEFINITIONS))


async def _led_by(store: ContextStore) -> tuple[str | None, tuple[str, ...]]:
    due = await _next(store)
    assert due is not None
    lead = due.wake if due.message is None else due.message.message_id
    return lead, due.claimed


async def test_the_oldest_message_leads_and_reads_the_others(tmp_path: Path) -> None:
    store = await _agent(tmp_path, _ended("first"))
    assert await _next(store) is None
    await _says(store, "one", at=2.0)
    await _says(store, "two", at=3.0)
    assert await _led_by(store) == ("one", ("two",))
    due = await _next(store)
    assert due is not None
    assert due.occurred_at == 2.0
    assert due.wake is None
    await store.log.close()


async def test_a_message_leads_the_reminder_that_waits_beside_it(
    tmp_path: Path,
) -> None:
    """The turn is the person's; the reminder never takes their message."""

    last = _ended("first")
    reminder = _reminded(after=last.origin.operation_id).model_copy(
        update={"ended": False}
    )
    store = await _agent(tmp_path, last, work_item("task"), reminder)
    assert await _led_by(store) == ("reminded", ())
    await _says(store, "one")
    assert await _led_by(store) == ("one", ("reminded",))
    await store.log.close()


@pytest.mark.parametrize(
    "held",
    [
        {"paused": True},
        {"lifecycle": ContextLifecycle.CLOSED},
        {"creation_requires_activation": True},
    ],
)
async def test_nothing_starts_where_an_agent_must_not_work(
    tmp_path: Path, held: dict[str, object]
) -> None:
    store = await _agent(tmp_path)
    await _says(store, "one")
    assert await _next(store) is not None
    await _context(store, **held)
    assert await _next(store) is None
    await store.log.close()


async def test_one_inference_runs_at_a_time(tmp_path: Path) -> None:
    store = await _agent(tmp_path, queued_inference("first"))
    await _says(store, "one")
    assert await _next(store) is None
    await store.step(lambda tx: tx.put(_ended("first")))
    assert await _led_by(store) == ("one", ())
    await store.log.close()


@pytest.mark.parametrize("layer", [AgentRole.WORKSPACE, AgentRole.CHILD])
async def test_a_new_agent_opens_unless_a_message_waits(
    tmp_path: Path, layer: AgentRole
) -> None:
    store = await _agent(tmp_path, layer=layer, instructions="Watch the mail.")
    assert await _led_by(store) == ("opened", ())
    await _says(store, "one")
    assert await _led_by(store) == ("one", ())
    await store.step(lambda tx: tx.put(_ended("first")))
    assert await _led_by(store) == ("one", ())
    await store.log.close()


async def _again(store: ContextStore) -> NextInference | None:
    return await store.read(
        lambda rows: inference_with_what_waits(rows, _DEFINITIONS, OperationId("first"))
    )


async def _claims(store: ContextStore, name: str) -> None:
    claim = InputClaim(kind=InputClaimKind.INFERENCE, consumer_id="first")

    def take(tx: ContextTransaction) -> None:
        entry = tx.get(INPUT, name)
        assert entry is not None
        tx.put(entry.model_copy(update={"claimed_by": claim}))

    await store.step(take)


async def test_an_inference_no_model_answered_takes_what_arrives(
    tmp_path: Path,
) -> None:
    """A message leads the opening, as if both had waited from the start."""

    opening = queued_inference("first")
    store = await _agent(tmp_path, opening)
    assert await _again(store) is None
    await _says(store, "one", at=2.0)
    await _says(store, "two", at=3.0)
    due = await _again(store)
    assert due is not None
    assert due.message is not None
    assert (due.message.message_id, due.wake) == ("one", None)
    assert (due.occurred_at, due.claimed) == (2.0, ("two",))
    await store.log.close()


async def test_the_message_an_inference_answers_stays_its_lead(tmp_path: Path) -> None:
    store = await _agent(tmp_path)
    await _says(store, "one", at=2.0)
    await store.step(
        lambda tx: tx.put(
            queued_inference(
                "first",
                origin=ContextInferenceOrigin(
                    operation_id=OperationId("first"),
                    input_message_id=MessageId("one"),
                ),
                communication_origin=RunCommunicationOrigin(
                    channel_id=CONVERSATION,
                    source_context_id=CONTEXT,
                    message_id=MessageId("one"),
                ),
            )
        )
    )
    await _claims(store, "one")
    assert await _again(store) is None
    await _says(store, "two", at=3.0)
    due = await _again(store)
    assert due is not None
    assert due.message is not None
    assert (due.message.message_id, due.claimed) == ("one", ("two",))
    await store.log.close()


@pytest.mark.parametrize(
    ("row", "context"),
    [
        (_turn("first"), {}),
        (queued_inference("first", maintenance=True), {}),
        (queued_inference("first", goal_revision=7), {}),
        (queued_inference("other"), {}),
        (_ended("first"), {}),
        (queued_inference("first"), {"paused": True}),
    ],
    ids=["answered", "maintenance", "old-goal", "another", "ended", "paused"],
)
async def test_such_an_inference_takes_nothing_more(
    tmp_path: Path, row: BaseModel, context: dict[str, object]
) -> None:
    held = () if isinstance(row, InferenceAdmission) else (queued_inference("first"),)
    store = await _agent(tmp_path, *held, row)
    await _says(store, "one")
    await _context(store, **context)
    assert await _again(store) is None
    await store.log.close()


async def test_work_that_ran_full_takes_no_message(tmp_path: Path) -> None:
    store = await _agent(
        tmp_path,
        queued_inference(
            "first",
            origin=ContextInferenceOrigin(
                operation_id=OperationId("first"), input_message_id=MessageId("full")
            ),
        ),
        _full("full", 1, "asked"),
    )
    await _claims(store, "full")
    await _says(store, "one")
    assert await _again(store) is None
    await store.log.close()


async def test_an_event_an_inference_does_not_take_never_admits_it_again(
    tmp_path: Path,
) -> None:
    store = await _agent(tmp_path, queued_inference("first"), _full("full", 1, "asked"))
    # It wakes the Agent for an Inference of its own, after this one.
    assert await _again(store) is None
    await _says(store, "one")
    again = await _again(store)
    assert again is not None and again.message is not None
    assert (again.message.message_id, again.claimed) == ("one", ())
    await store.log.close()


@pytest.mark.parametrize(
    ("action", "phase"),
    [
        (ContextControlAction.RESUME, InferencePhase.PAUSED),
        (ContextControlAction.RETRY, InferencePhase.FAILED),
    ],
)
async def test_a_control_is_answered_once(
    tmp_path: Path, action: ContextControlAction, phase: InferencePhase
) -> None:
    store = await _agent(
        tmp_path,
        _ended("first", phase),
        control_action=action,
        control_inference_id=OperationId("first"),
        control_message_id=MessageId("go-on"),
        control_occurred_at=OccurredAt(7.0),
    )
    due = await _next(store)
    assert due == NextInference(
        message=None, wake=MessageId("go-on"), occurred_at=OccurredAt(7.0)
    )
    goes_on = _ended("second", continued_from=OperationId("first"))
    await store.step(lambda tx: tx.put(goes_on))
    assert await _next(store) is None
    await store.log.close()


async def test_a_message_that_led_a_resumed_inference_answers_the_control(
    tmp_path: Path,
) -> None:
    """Such an Inference continues none; the Context rests all the same."""

    store = await _agent(
        tmp_path,
        _ended("first", InferencePhase.PAUSED),
        control_action=ContextControlAction.RESUME,
        control_inference_id=OperationId("first"),
        control_message_id=MessageId("go-on"),
        control_occurred_at=OccurredAt(7.0),
    )
    await _says(store, "one")
    due = await _next(store)
    assert due is not None
    assert due.message is not None
    assert due.wake == "go-on"
    await store.step(
        lambda tx: tx.put(_ended("second", request_message_id=MessageId("go-on")))
    )
    due = await _next(store)
    assert due is not None
    assert due.wake is None
    assert (
        await store.read(lambda rows: work_at_hand(rows, lambda _entry: False)) is None
    )
    await store.log.close()


async def test_work_that_ran_full_goes_on_after_its_maintenance(tmp_path: Path) -> None:
    asked = MaintenanceRequest(
        request_id=MessageId("asked"), reason="Full", at=OccurredAt(6.0), urgent=True
    )
    store = await _agent(
        tmp_path,
        _ended("first"),
        ContextSectionsHead(seeded=True, requests=(asked,)),
        _full("full", 1, "asked"),
    )
    assert await _next(store) is None
    await store.step(lambda tx: tx.put(ContextSectionsHead(seeded=True)))
    assert await _led_by(store) == ("full", ())
    # The work goes first, by itself; the message waits for the next Inference.
    await _says(store, "one")
    assert await _led_by(store) == ("full", ())
    await store.log.close()


async def test_open_work_is_named_once_when_an_agent_goes_idle(tmp_path: Path) -> None:
    store = await _agent(tmp_path, _ended("first"), work_item("task"))

    async def forgotten() -> tuple[str, ...] | None:
        found = await store.read(lambda rows: forgotten_work(rows, _DEFINITIONS))
        if found is None:
            return None
        reminder, at = found
        assert at == 5.0
        return reminder.open_work_item_ids

    assert await forgotten() == ("task",)
    await _says(store, "one")
    assert await forgotten() is None
    await store.log.close()


async def test_a_reminder_is_never_followed_by_another(tmp_path: Path) -> None:
    reminded = _reminded()
    store = await _agent(
        tmp_path,
        _ended("first", request_message_id=reminded.message_id),
        work_item("task"),
        reminded,
    )
    assert await store.read(lambda rows: forgotten_work(rows, _DEFINITIONS)) is None
    await store.log.close()


@pytest.mark.parametrize(
    ("found", "reminds"),
    [
        (ReleasedRunState.ENDED, False),
        (ReleasedRunState.STOPPED, False),
        (ReleasedRunState.GOES_ON, True),
    ],
)
async def test_only_a_released_run_that_went_on_is_followed_by_a_reminder(
    tmp_path: Path, found: ReleasedRunState, reminds: bool
) -> None:
    store = await _agent(
        tmp_path, _ended("released", at_upgrade=found), work_item("task")
    )
    reminder = await store.read(lambda rows: forgotten_work(rows, _DEFINITIONS))
    assert (reminder is not None) is reminds
    # Nor does a delegator hear, by the upgrade alone, that its owner stopped.
    assert await _stops(store) is None
    await store.log.close()


async def test_an_item_is_named_again_only_after_news_of_it(tmp_path: Path) -> None:
    store = await _agent(tmp_path, _ended("first"), work_item("task"))
    commands = {**DELEGATION_COMMANDS, **WORK_COMMANDS}
    item = {"work_item_id": WorkItemId("task"), "occurred_at": OccurredAt(6.0)}

    async def forgotten() -> WorkIdleReminded | None:
        found = await store.read(lambda rows: forgotten_work(rows, _DEFINITIONS))
        return None if found is None else found[0]

    async def reminds(message: str) -> None:
        reminder = await forgotten()
        assert reminder is not None
        await store.run(
            commands,
            REMIND_IDLE_WORK,
            RemindIdleWork(
                reminder=reminder,
                message_id=MessageId(message),
                occurred_at=OccurredAt(6.0),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("test"),
                ),
            ),
            command_id=message,
        )
        told = await store.read(lambda rows: rows.get(INPUT, message))
        assert told is not None
        await store.step(
            lambda tx: tx.put(
                told.model_copy(update={"ended": True}),
                # Something else woke this turn, which the reminder does not know.
                _ended(f"after-{message}"),
            )
        )

    await reminds("one")
    assert await forgotten() is None
    # The delegator of the item hears of the stop of this turn all the same.
    stop = await _stops(store)
    assert stop is not None and stop.after_inference_id == "after-one"

    async def updates(message: str, **changes: object) -> None:
        await store.run(
            commands,
            UPDATE_WORK,
            UpdateWorkItem.model_validate(
                {**item, "message_id": MessageId(message), **changes}
            ),
            command_id=message,
        )

    await updates("progress", progress="Half")
    assert await forgotten() is None
    # It declares a wait for a call that has ended: nothing more will come.
    await updates(
        "waits", waiting_for=WorkWait(kind=WorkWaitKind.OPERATION, target_id="gone")
    )
    await reminds("two")
    assert await forgotten() is None

    await store.run(
        commands, COMPLETE_WORK, completes("task", "ends", at=7.0), command_id="ends"
    )
    await store.run(
        commands,
        START_WORK,
        StartWorkItem.model_validate({**item, "message_id": MessageId("starts")}),
        command_id="starts",
    )
    assert await forgotten() is not None
    await store.log.close()


def _reminded(after: str = "before") -> InboxEntry:
    return inbox_entry(
        MessageId("reminded"),
        source_context_id=CONTEXT,
        name=WORK_IDLE_REMINDED,
        payload={
            "context_id": str(CONTEXT),
            "after_inference_id": after,
            "open_work_item_ids": ["task"],
        },
    ).model_copy(update={"ended": True})


async def _stops(store: ContextStore) -> StoppedAgent | None:
    return await store.read(lambda rows: stopped_agent(rows, _DEFINITIONS))


async def test_an_agent_stopped_once_the_turn_of_its_reminder_ended(
    tmp_path: Path,
) -> None:
    said = InferenceNote(
        inference_id=OperationId("first"), text="Half done.", at=OccurredAt(5.0)
    )
    store = await _agent(tmp_path, _ended("first"), work_item("task"), said)
    # It is reminded first.
    assert await _stops(store) is None
    await store.step(
        lambda tx: tx.put(
            _reminded(), _ended("second", request_message_id=MessageId("reminded"))
        )
    )
    stop = StoppedAgent(
        after_inference_id=OperationId("second"), at=OccurredAt(5.0), reply=said
    )
    assert await _stops(store) == stop
    # Maintenance after it is no turn: it neither reminds nor stops again.
    upkeep = _ended("upkeep", maintenance=True)
    await store.step(
        lambda tx: tx.put(
            upkeep,
            said.model_copy(
                update={"inference_id": OperationId("upkeep"), "text": "Tidied."}
            ),
        )
    )
    assert await _stops(store) == stop
    assert await store.read(lambda rows: forgotten_work(rows, _DEFINITIONS)) is None
    await _says(store, "one")
    assert await _stops(store) is None
    await store.log.close()


@pytest.mark.parametrize("origin", list(EventSubscriptionOrigin))
async def test_only_a_watch_the_agent_set_keeps_its_work_from_resting(
    tmp_path: Path, origin: EventSubscriptionOrigin
) -> None:
    watch = EventSubscriptionRecord(
        subscription=HeldSubscription(
            subscription_id=SubscriptionId("watch"),
            owner_context_id=CONTEXT,
            origin=origin,
            source=FileEventSource(paths=("AGENTS.md",), recursive=False),
            filesystem_source=prepared_host_watch_source(tmp_path),
        ),
        registered_message_id=MessageId("registered"),
        registered_at=OccurredAt(1.0),
    )
    store = await _agent(
        tmp_path,
        _ended("first", request_message_id=MessageId("reminded")),
        work_item("task"),
        _reminded(),
        watch,
    )
    stopped = await _stops(store)
    assert (stopped is not None) == (origin is EventSubscriptionOrigin.RUNTIME)
    await store.log.close()

    idle = await _agent(tmp_path / "idle", _ended("first"), watch)
    reason = await idle.read(lambda rows: work_at_hand(rows, lambda entry: False))
    expected = "subscription" if origin is EventSubscriptionOrigin.AGENT else None
    assert reason == expected
    await idle.log.close()


@pytest.mark.parametrize(
    "awaited",
    [
        Delegation(
            delegation_id=MessageId("handed"),
            receiver_context_id=ContextId("child"),
            work_item_id=WorkItemId("part"),
            request_message_id=MessageId("asked"),
            task="A part",
            sent_at=OccurredAt(1.0),
        ),
        queued_inference("next"),
    ],
    ids=["delegated work", "inference"],
)
async def test_an_agent_that_awaits_something_has_not_stopped(
    tmp_path: Path, awaited: BaseModel
) -> None:
    store = await _agent(
        tmp_path,
        _ended("first", request_message_id=MessageId("reminded")),
        work_item("task"),
        _reminded(),
    )
    assert await _stops(store) is not None
    await store.step(lambda tx: tx.put(awaited))
    assert await _stops(store) is None
    await store.log.close()


_HANDED = Delegation(
    delegation_id=MessageId("handed"),
    receiver_context_id=ContextId("child"),
    work_item_id=WorkItemId("part"),
    request_message_id=MessageId("asked"),
    task="A part",
    sent_at=OccurredAt(1.0),
)


def _rewrite_handed(path: Path, body: str | bytes) -> str | bytes:
    """Put this in the delegation's row, and give back what it held."""

    with closing(sqlite3.connect(path / "domain.db")) as connection, connection:
        ((held,),) = connection.execute(
            "SELECT body FROM object WHERE kind = ? AND key = 'handed'",
            (DELEGATION.name,),
        ).fetchall()
        connection.execute(
            "UPDATE object SET body = ? WHERE kind = ? AND key = 'handed'",
            (body, DELEGATION.name),
        )
    return held


@pytest.mark.parametrize("told_by", ["result", "reply"])
async def test_an_input_waits_while_the_delegation_it_belongs_to_does_not_read(
    tmp_path: Path, told_by: str
) -> None:
    helper = agent_endpoint(ContextId("child"))
    sender = helper.endpoint_id
    store = await _agent(
        tmp_path,
        _ended("first"),
        _HANDED,
        endpoint_row(helper),
        *channel_rows(CONVERSATION, AGENT, PERSON, helper.endpoint_id)[1:],
    )
    if told_by == "reply":
        said = post("told", sender=sender, reply_to="asked", at=1.5).message
        arrived = inbox_entry(
            said.message_id,
            source_context_id=ContextId("child"),
            channel_id=CONVERSATION,
            position=LogPosition(1),
        )
        await store.step(lambda tx: (tx.put(said), tx.put(arrived)))
    else:
        entry = inbox_entry(
            MessageId("told"),
            source_context_id=CONTEXT,
            position=LogPosition(1),
            name=DELEGATION_SETTLED,
            payload={
                "delegation_id": "handed",
                "receiver_context_id": "child",
                "work_item_id": "part",
                "outcome": {"phase": "completed", "terminal_message_id": "done"},
            },
        )
        await store.step(lambda tx: tx.put(entry))

    async def needs() -> str | None:
        return await store.read(
            lambda rows: work_at_hand(
                rows, lambda entry: entry_wakes(rows, entry, _DEFINITIONS)
            )
        )

    assert await _next(store) is not None
    held = _rewrite_handed(tmp_path, b"{}")
    assert await _next(store) is None
    assert await needs() != "input"
    ((waiting, refused),) = await store.read(refused_inputs)
    assert waiting.message_id == "told"
    assert (refused.kind, refused.key) == (DELEGATION.name, "handed")
    # A person is answered meanwhile, and that Inference does not take it along.
    _rewrite_handed(tmp_path, held)
    await _says(store, "hello")
    _rewrite_handed(tmp_path, b"{}")
    assert await _led_by(store) == ("hello", ())
    _rewrite_handed(tmp_path, held)
    assert await store.read(refused_inputs) == ()
    lead, others = await _led_by(store)
    assert {lead, *others} == {"told", "hello"}
    await store.log.close()


def _damage_input(path: Path, key: str) -> None:
    with closing(sqlite3.connect(path / "domain.db")) as connection, connection:
        changed = connection.execute(
            "UPDATE object SET body = ? WHERE kind = ? AND key = ?",
            (b"{}", INPUT.name, key),
        )
        assert changed.rowcount == 1


async def test_a_damaged_input_hides_the_owner_of_a_channel_only_when_it_alone_says_it(
    tmp_path: Path,
) -> None:
    helper = agent_endpoint(ContextId("child"))
    said = post("sent", sender=helper.endpoint_id, at=1.5).message

    def arrived(name: str, at: int) -> InboxEntry:
        return inbox_entry(
            MessageId(name),
            source_context_id=ContextId("child"),
            source_message_id=said.message_id,
            channel_id=CONVERSATION,
            position=LogPosition(at),
        )

    store = await _agent(tmp_path, _ended("first"), endpoint_row(helper), said)
    await store.step(lambda tx: tx.put(arrived("copy-1", 1), arrived("copy-2", 2)))

    async def owner() -> ContextId:
        return await store.read(lambda rows: channel_owner(rows, CONVERSATION))

    _damage_input(tmp_path, "copy-1")
    assert await owner() == "child"
    _damage_input(tmp_path, "copy-2")
    with pytest.raises(StoredRowInvalid):
        await owner()


async def test_an_opening_that_was_lost_is_begun_again(tmp_path: Path) -> None:
    store = await _agent(
        tmp_path,
        queued_inference(
            "first",
            origin=ContextInferenceOrigin(
                operation_id=OperationId("first"), input_message_id=MessageId("opened")
            ),
        ),
        layer=AgentRole.WORKSPACE,
        instructions="Watch the mail.",
    )
    assert await store.read(has_begun)
    with closing(sqlite3.connect(tmp_path / "domain.db")) as connection, connection:
        connection.execute(
            "UPDATE object SET body = ? WHERE kind = ?", (b"{}", INFERENCE.name)
        )
    assert not await store.read(has_begun)
    assert await _led_by(store) == ("opened", ())
    # The next one has begun with it.
    await store.step(lambda tx: tx.put(queued_inference("second")))
    assert await store.read(has_begun)


def _damage_input(path: Path, key: str) -> None:
    with closing(sqlite3.connect(path / "domain.db")) as connection, connection:
        changed = connection.execute(
            "UPDATE object SET body = ? WHERE kind = ? AND key = ?",
            (b"{}", INPUT.name, key),
        ).rowcount
    assert changed == 1


async def test_a_damaged_input_that_nothing_took_wakes_the_agent(
    tmp_path: Path,
) -> None:
    store = await _agent(tmp_path, _ended("first"))
    said = post("told", sender=PERSON, at=1.5).message
    arrived = inbox_entry(
        said.message_id,
        source_context_id=ContextId("child"),
        channel_id=CONVERSATION,
        position=LogPosition(1),
        name=CONTEXT_MESSAGE_RECEIVED,
    )
    await store.step(lambda tx: (tx.put(said), tx.put(arrived)))
    _damage_input(tmp_path, "told")
    assert (
        await store.read(
            lambda rows: work_at_hand(
                rows, lambda entry: input_wakes_agent(rows, entry, _DEFINITIONS)
            )
        )
        == "input"
    )
    await store.log.close()


async def test_a_message_that_addresses_nobody_leaves_no_input_to_lose(
    tmp_path: Path,
) -> None:
    store = await _agent(tmp_path, _ended("first"))
    ambient = post("beside", at=1.5)
    ambient = ambient.model_copy(
        update={
            "message": ambient.message.model_copy(
                update={"addressing": MessageAddressing.AMBIENT}
            )
        }
    )
    await commit(store, MESSAGE_COMMANDS, POST_MESSAGE, ambient, command_id="beside")
    assert await store.read(lambda rows: rows.number(INPUT, "beside")) is None
    await store.log.close()
