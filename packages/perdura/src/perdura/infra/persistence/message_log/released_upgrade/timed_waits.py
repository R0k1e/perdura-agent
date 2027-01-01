"""Keep what a released Agent waited for, and the time it asked to be woken at.

A WorkItem that waited for the answer to one Message, or for one hand-off that
is still open, declares that wait in its current form.

A released Agent could wait on a WorkItem with a time limit, and suspend itself
for some seconds. Each stored a deadline the Host fired, after a restart too.
Neither call exists any more, so a deadline whose end the Agent has not seen
becomes a timer with one firing, registered for the same time:

- its function wakes the model with what was waited for and since when, which
  the history may no longer say;
- where the release would have woken nobody, the function ends quietly: the
  WorkItem ended, or the Agent took a turn after it suspended itself;
- a deadline already past when the store is upgraded has fired, and its function
  is run once, at the start;
- so has one that fired in the release while no Step began after it, as in a
  paused workspace: its notice goes with the wait, and the Agent never read it.

A Maintenance of the release is no turn the Agent took: v0.1.4 forgot the end of
a suspend once one had run, and the Agent slept on.

A deadline whose firing a later Step could read, or that was cancelled, is not
carried, nor one of a closed Context, of a wait that is over, or of a suspend
something else ended before.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from hashlib import sha256
from time import time

from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.plugin.events import (
    REGISTER_EVENT_SUBSCRIPTION,
    SUBSCRIPTION_NAME_MAX_CHARS,
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    FireOrdinal,
    RegisterEventSubscription,
    SubscriptionId,
    TimerAtSource,
    TimerEventValue,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.events.firing_rows import event_source
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventSubscriptionRecord,
    EventSubscriptionRegistered,
    HeldSubscription,
    event_action_id,
)
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.work.records import WorkWait, WorkWaitKind
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
)
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict

from ..payload_bytes import decode_payload_bytes
from ..retired_partitions import RetiredPartition
from .retired import append_retired
from .retired_work import append_settlements
from .stored_records import (
    ReleasedRecord,
    released_owner,
    released_partitions,
    released_records,
    rewrite_record,
)
from .workspace_delegations import handed_work

# How much of a goal, or of what the Agent said, the sentence quotes.
_QUOTED_CHARS = 300


class _Shape(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class _WorkTarget(_Shape):
    registration_id: str
    work_item_id: str


class _SuspendTarget(_Shape):
    run_id: str
    step_id: str
    timeout_seconds: float


class _ScheduleFact(_Shape):
    schedule_id: str


class _StartedStep(_Shape):
    step_id: str
    run_id: str
    mode: str = "normal"


class _StepStarted(_Shape):
    step: _StartedStep


class _Execution(_Shape):
    canonical_code: str | None = None
    intent_summary: str | None = None


class _Step(_Shape):
    execution: _Execution | None = None


class _Purpose(_Shape):
    schedule_id: str
    purpose: str
    phase: str


class _Deadline(_Shape):
    schedule_id: str
    due_at: float
    target: _WorkTarget | _SuspendTarget


class _Awaited(_Shape):
    context_id: str | None = None


class _Match(_Shape):
    reply_to: str | None = None
    awaited_identity: _Awaited | None = None


class _Condition(_Shape):
    matches: tuple[_Match, ...] = ()


class _Wait(_Shape):
    registration_id: str
    wait: _Condition


class _Item(_Shape):
    work_item_id: str
    goal: str
    active_wait: _Wait | None = None


class _Invocation(_Shape):
    run_id: str


class _Run(_Shape):
    invocation: _Invocation
    phase: str


class _Metadata(_Shape):
    lifecycle: str


class _Wake(BaseModel):
    """One deadline still to fire: whose Run asked, and what its timer does."""

    model_config = ConfigDict(frozen=True)

    schedule_id: str
    due_at: OccurredAt
    run_id: RunId
    name: str
    action: EventFunctionAction


def _action(schedule_id: str, body: str) -> EventFunctionAction:
    name = f"released_wait_{sha256(schedule_id.encode('utf-8')).hexdigest()[:12]}"
    return EventFunctionAction(name=name, code=f"async def {name}(event):\n{body}")


def _waits_on(target: _WorkTarget, item: _Item) -> bool:
    """The release fired it while the WorkItem still held this wait."""

    wait = item.active_wait
    return wait is not None and wait.registration_id == target.registration_id


def _work_wake(deadline: _Deadline, item: _Item, run_id: str, since: str) -> _Wake:
    goal = clip_cell(" ".join(item.goal.split()), _QUOTED_CHARS)
    reason = (
        f"The time you set on {since} for waiting on the WorkItem "
        f"{json.dumps(goal, ensure_ascii=False)} ({item.work_item_id}) is over, "
        "and it is still open."
    )
    return _Wake(
        schedule_id=deadline.schedule_id,
        due_at=OccurredAt(deadline.due_at),
        run_id=RunId(run_id),
        name=f"Wait on: {goal}"[:SUBSCRIPTION_NAME_MAX_CHARS].rstrip(),
        action=_action(
            deadline.schedule_id,
            f"    if me.get({item.work_item_id!r}).phase == 'active':\n"
            f"        raise NeedsDecision({reason!r})\n",
        ),
    )


def _suspend_wake(
    deadline: _Deadline, target: _SuspendTarget, step: _Step, since: str
) -> _Wake:
    ran = step.execution
    said = None if ran is None else ran.intent_summary or ran.canonical_code
    reason = (
        f"On {since} you suspended yourself for {target.timeout_seconds:g} seconds, "
        "and that time is over."
    )
    if said:
        quoted = clip_cell(" ".join(said.split()), _QUOTED_CHARS)
        reason += f" You said then: {json.dumps(quoted, ensure_ascii=False)}"
    return _Wake(
        schedule_id=deadline.schedule_id,
        due_at=OccurredAt(deadline.due_at),
        run_id=RunId(target.run_id),
        name="End of a timed suspend",
        # Code of a turn after the upgrade has an `r_` id, and only such a turn
        # leaves a thought. The code of a subscription leaves a settlement at
        # most, and is no turn.
        action=_action(
            deadline.schedule_id,
            "    entries = (*me.context.history, *me.context.tail)\n"
            "    if not any(\n"
            "        entry['kind'] == 'thought'\n"
            "        or entry['kind'] != 'settlement'\n"
            "        and any(str(source).startswith('r_') for source in entry['sources'])\n"
            "        for entry in entries\n"
            "    ):\n"
            f"        raise NeedsDecision({reason!r})\n",
        ),
    )


def _wakes(connection: sqlite3.Connection) -> list[_Wake]:
    held = released_partitions(connection)

    def records(partition: RetiredPartition) -> Iterator[ReleasedRecord]:
        return (
            released_records(connection, partition) if partition in held else iter(())
        )

    turn = _last_turn(connection)
    if turn is None:
        return []
    last_step, last_position = turn
    # A record names the position its state was saved at, which can be later than
    # its fact, so the log says whether a Step came after the firing.
    unread = set(_schedule_facts(connection, "schedule.fired", after=last_position))
    deadlines = [
        _Deadline.model_validate_json(record.body)
        for record in records(RetiredPartition.SCHEDULE)
        if (kept := _Purpose.model_validate_json(record.body)).purpose
        in {"work_deadline", "suspend_deadline"}
        and (kept.phase == "pending" or kept.schedule_id in unread)
    ]
    if not deadlines or any(
        _Metadata.model_validate_json(record.body).lifecycle != "open"
        for record in records(RetiredPartition.METADATA)
    ):
        return []
    items = {
        record.key: _Item.model_validate_json(record.body)
        for record in records(RetiredPartition.WORK_ITEM)
    }
    phases = {
        run.invocation.run_id: run.phase
        for run in (
            _Run.model_validate_json(record.body)
            for record in records(RetiredPartition.RUN)
        )
    }
    steps = {
        record.key: _Step.model_validate_json(record.body)
        for record in records(RetiredPartition.STEP)
    }
    registered = _schedule_facts(connection, "schedule.registered")
    wakes: list[_Wake] = []
    for deadline in deadlines:
        fired = deadline.schedule_id in unread
        since = render_iso_timestamp(
            registered[deadline.schedule_id], timezone_name=None
        )
        if isinstance(target := deadline.target, _WorkTarget):
            item = items[target.work_item_id]
            if fired or _waits_on(target, item):
                wakes.append(_work_wake(deadline, item, last_step.run_id, since))
        elif last_step.step_id == target.step_id and (
            fired or phases[target.run_id] == "waiting"
        ):
            wakes.append(_suspend_wake(deadline, target, steps[target.step_id], since))
    return wakes


def _last_turn(connection: sqlite3.Connection) -> tuple[_StartedStep, int] | None:
    """The last Step that was no Maintenance, and its place in the log."""

    for position, payload in connection.execute(
        "SELECT seq, data_json FROM message_log WHERE name = 'step.started' "
        "ORDER BY seq DESC"
    ):
        step = _StepStarted.model_validate_json(decode_payload_bytes(payload)).step
        if step.mode != "maintenance":
            return step, int(position)
    return None


def _schedule_facts(
    connection: sqlite3.Connection, name: str, *, after: int = 0
) -> dict[str, float]:
    """When each deadline had this fact, of those after a place in the log."""

    return {
        _ScheduleFact.model_validate_json(decode_payload_bytes(payload)).schedule_id: at
        for at, payload in connection.execute(
            "SELECT occurred_at, data_json FROM message_log WHERE name = ? AND seq > ?",
            (name, after),
        )
    }


def carry_timed_waits(connection: sqlite3.Connection) -> None:
    """Register each deadline still to fire as a timer with one firing."""

    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    now = OccurredAt(time())
    wakes = _wakes(connection)
    for wake in wakes:
        _register(connection, ContextId(owner.owner_id), wake, now)


class _Awaiting(_Shape):
    run_id: str | None = None


class _Posted(_Shape):
    message_id: str
    content: _Awaiting


def _declared(
    connection: sqlite3.Connection, wait: _Wait, closed: frozenset[str]
) -> WorkWait | None:
    """The wait a WorkItem can declare: one Message, or one open hand-off."""

    if len(wait.wait.matches) != 1:
        return None
    (match,) = wait.wait.matches
    if match.reply_to in closed:
        return None
    if match.reply_to is not None:
        return WorkWait(kind=WorkWaitKind.MESSAGE, target_id=match.reply_to)
    if match.awaited_identity is None or match.awaited_identity.context_id is None:
        return None
    handed = handed_work(connection).get(ContextId(match.awaited_identity.context_id))
    if handed is None:
        return None
    return WorkWait(kind=WorkWaitKind.WORK_ITEM, target_id=str(handed))


def declare_waits(connection: sqlite3.Connection) -> None:
    """Only a card that still names a Run after conversion is closed."""

    items = tuple(released_records(connection, RetiredPartition.WORK_ITEM))
    if not items:
        return
    closed = frozenset(
        posted.message_id
        for record in released_records(
            connection, RetiredPartition.COMMUNICATION_MESSAGE
        )
        if (posted := _Posted.model_validate_json(record.body)).content.run_id
        is not None
    )
    for record in items:
        fields = record.fields
        if "active_wait" in fields:
            held = _Item.model_validate_json(record.body).active_wait
            del fields["active_wait"]
            declared = None if held is None else _declared(connection, held, closed)
            if declared is not None:
                fields["waiting_for"] = declared.model_dump(mode="json")
            rewrite_record(connection, RetiredPartition.WORK_ITEM, record.key, fields)


def _register(
    connection: sqlite3.Connection, owner: ContextId, wake: _Wake, now: OccurredAt
) -> None:
    def identity(role: str) -> str:
        return sha256(
            f"perdura.released-wait\0{role}\0{wake.schedule_id}".encode()
        ).hexdigest()

    subscription = EventSubscription(
        subscription_id=SubscriptionId(f"event:{identity('subscription')}"),
        owner_context_id=owner,
        registered_by_run_id=wake.run_id,
        source=TimerAtSource(fire_at=float(wake.due_at)),
        filesystem_source=None,
        action=wake.action,
        origin=EventSubscriptionOrigin.AGENT,
        name=wake.name,
    )
    held = HeldSubscription.of(subscription)
    subscription_id = subscription.subscription_id
    registered = MessageId(identity("registered"))
    (latest,) = connection.execute(
        "SELECT max(occurred_at) FROM message_log"
    ).fetchone()
    at = OccurredAt(float(latest))
    facts = [
        Message(
            meta=MessageMeta(
                id=registered,
                name=EVENT_SUBSCRIPTION_REGISTERED,
                source=event_source(),
                at=at,
            ),
            data=EventSubscriptionRegistered(subscription=held, timer_armed=True),
        )
    ]
    record = EventSubscriptionRecord(
        subscription=held,
        registered_message_id=registered,
        registered_at=at,
        due_at=wake.due_at,
    )
    occurrence = None
    if wake.due_at <= now:
        occurrence = EventOccurrence(
            message_id=MessageId(identity("fired")),
            subscription_id=subscription_id,
            occurred_at=now,
            source=TimerEventValue(
                schedule_id=record.schedule_id,
                fired_at=now,
                fire_ordinal=FireOrdinal(1),
            ),
            action=held.action,
            waits=True,
        )
        record = record.model_copy(
            update={"due_at": None, "last_fired_at": now, "fire_count": 1}
        )
        facts.append(
            Message(
                meta=MessageMeta(
                    id=occurrence.message_id,
                    name=EVENT_FIRED,
                    source=event_source(),
                    at=now,
                    caused_by=registered,
                ),
                data=EventFired(
                    subscription_id=subscription_id, runs_code=True, last_firing=True
                ),
            )
        )
    end = LogPosition(
        append_settlements(
            connection,
            [
                (
                    Command(
                        command_id=CommandId(identity("command")),
                        name=REGISTER_EVENT_SUBSCRIPTION,
                        data=RegisterEventSubscription(
                            subscription=subscription,
                            event_message_id=registered,
                            occurred_at=at,
                        ),
                    ),
                    tuple(facts),
                )
            ],
        )
    )
    append_retired(
        connection,
        RetiredPartition.EVENT_ACTION,
        event_action_id(wake.action),
        wake.action,
        end,
    )
    append_retired(
        connection, RetiredPartition.EVENT_SUBSCRIPTION, subscription_id, record, end
    )
    if occurrence is not None:
        append_retired(
            connection,
            RetiredPartition.EVENT_OCCURRENCE,
            occurrence.message_id,
            occurrence,
            end,
        )


__all__ = ["carry_timed_waits", "declare_waits"]
