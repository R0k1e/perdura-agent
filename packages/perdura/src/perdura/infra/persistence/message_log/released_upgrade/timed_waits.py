"""Keep the time a released Agent asked to be woken at.

A released Agent could wait on a WorkItem with a time limit, and suspend itself
for some seconds. Each stored a deadline the Host fired, after a restart too.
Neither call exists any more, so a deadline whose end the Agent has not seen
becomes a timer with one firing, registered for the same time:

- its function wakes the model with one sentence that says what was waited for;
- where the release would have woken nobody, the function ends quietly: the
  WorkItem ended, or the Agent took a turn after it suspended itself;
- a deadline already past when the store is upgraded has fired, and its function
  is run once, at the start;
- so has one that fired in the release while no Step began after it, as in a
  paused workspace: its notice goes with the wait, and the Agent never read it.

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

# How much of a WorkItem's goal the sentence quotes.
_GOAL_CHARS = 300


class _Shape(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class _WorkTarget(_Shape):
    registration_id: str
    work_item_id: str


class _SuspendTarget(_Shape):
    run_id: str
    step_id: str
    timeout_seconds: float


class _Fired(_Shape):
    schedule_id: str


class _Purpose(_Shape):
    schedule_id: str
    purpose: str
    phase: str


class _Deadline(_Shape):
    schedule_id: str
    due_at: float
    target: _WorkTarget | _SuspendTarget


class _Wait(_Shape):
    registration_id: str


class _Item(_Shape):
    work_item_id: str
    goal: str
    active_wait: _Wait | None = None


class _Invocation(_Shape):
    run_id: str


class _Run(_Shape):
    invocation: _Invocation
    phase: str
    step_ids: tuple[str, ...] = ()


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


def _work_wake(deadline: _Deadline, item: _Item, run_id: str) -> _Wake:
    goal = clip_cell(" ".join(item.goal.split()), _GOAL_CHARS)
    reason = (
        "The time you set for waiting on the WorkItem "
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


def _still_suspended(target: _SuspendTarget, latest: _Run) -> bool:
    """The release fired it while the Run still waited where it suspended."""

    return (
        latest.invocation.run_id == target.run_id
        and latest.phase == "waiting"
        and latest.step_ids[-1:] == (target.step_id,)
    )


def _suspend_wake(deadline: _Deadline, target: _SuspendTarget) -> _Wake:
    reason = (
        f"You suspended yourself for {target.timeout_seconds:g} seconds, "
        "and that time is over."
    )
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

    # A record names the position its state was saved at, which can be later than
    # its fact, so the log says whether a Step came after the firing.
    unread = {
        _Fired.model_validate_json(decode_payload_bytes(payload)).schedule_id
        for (payload,) in connection.execute(
            "SELECT data_json FROM message_log WHERE name = 'schedule.fired' AND seq > "
            "(SELECT coalesce(max(seq), 0) FROM message_log WHERE name = 'step.started')"
        )
    }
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
    # Only a Run could set a deadline.
    *_, newest = records(RetiredPartition.RUN)
    latest = _Run.model_validate_json(newest.body)
    wakes: list[_Wake] = []
    for deadline in deadlines:
        fired = deadline.schedule_id in unread
        if isinstance(target := deadline.target, _WorkTarget):
            item = items[target.work_item_id]
            if fired or _waits_on(target, item):
                wakes.append(_work_wake(deadline, item, latest.invocation.run_id))
        elif fired or _still_suspended(target, latest):
            wakes.append(_suspend_wake(deadline, target))
    return wakes


def carry_timed_waits(connection: sqlite3.Connection) -> None:
    """Register each deadline still to fire as a timer with one firing."""

    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    now = OccurredAt(time())
    wakes = _wakes(connection)
    _forget_waits(connection)
    for wake in wakes:
        _register(connection, ContextId(owner.owner_id), wake, now)


def _forget_waits(connection: sqlite3.Connection) -> None:
    """Take the wait out of each WorkItem; a timer holds what is left of it."""

    for record in tuple(released_records(connection, RetiredPartition.WORK_ITEM)):
        fields = record.fields
        if "active_wait" in fields:
            del fields["active_wait"]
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


__all__ = ["carry_timed_waits"]
