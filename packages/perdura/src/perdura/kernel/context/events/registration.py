"""Rules and result rows every subscription registration path shares."""

from __future__ import annotations

from textwrap import indent

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.canonical_code import parse_agent_code
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSourceKind,
    EventSubscription,
    EventSubscriptionStatus,
    RuntimeEventSourceSpec,
    SubscriptionId,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.events.models import (
    EventActionId,
    EventSubscriptionRecord,
    HeldSubscription,
)
from perdura.kernel.context.events.subscription_reads import sound_subscriptions
from perdura.kernel.context.rows import EVENT_ACTION, EVENT_OCCURRENCE, SUBSCRIPTION
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader

# The one source Personal watches: the messages it receives. Timer, file,
# webhook and WorkItem sources are continuing work, which belongs to a
# Workspace.
PERSONAL_EVENT_SOURCES = frozenset({EventSourceKind.MESSAGE})


def refuse_personal_source(role: AgentRole, source: RuntimeEventSourceSpec) -> None:
    """Refuse any subscription from Personal but one to its own messages."""

    if role is AgentRole.PERSONAL and source.kind not in PERSONAL_EVENT_SOURCES:
        raise OperationRefused(
            "Personal subscribes only to the messages it receives, so nothing "
            "was subscribed. Timers, files, webhooks and WorkItems are "
            "continuing work that belongs to a Workspace.",
            details={"source": source.kind.value},
        )


def missing_action(action_id: EventActionId) -> StoredRowInvalid:
    """A named function whose row is gone reads like a damaged one."""

    return StoredRowInvalid(
        kind=EVENT_ACTION.name, key=action_id, reason="The store holds no such row"
    )


def readable_action(
    rows: RowReader, action_id: EventActionId | None
) -> EventFunctionAction | StoredRowInvalid | None:
    """The function, or the damage of its row, for a list that shows the others."""

    try:
        return held_action(rows, action_id)
    except StoredRowInvalid as damage:
        return damage


def held_action(
    rows: RowReader, action_id: EventActionId | None
) -> EventFunctionAction | None:
    """The function of a subscription or of a firing."""

    if action_id is None:
        return None
    action = rows.get(EVENT_ACTION, action_id)
    if action is None:
        raise missing_action(action_id)
    return action


def subscription_row(subscription: EventSubscription) -> JsonObject:
    """What a registration returns: the subscription as it was committed."""

    return _row(subscription, subscription.action)


def _row(
    subscription: EventSubscription | HeldSubscription,
    action: EventFunctionAction | None,
) -> JsonObject:
    return {
        "subscription_id": str(subscription.subscription_id),
        "source": subscription.source.model_dump(mode="json"),
        "action": None if action is None else action.model_dump(mode="json"),
        "notify": subscription.notify.value,
    }


def subscription_handle_row(
    rows: RowReader, record: EventSubscriptionRecord | StoredRowInvalid
) -> JsonObject:
    """The current state of the retained subscription, through its owning snapshot.

    One whose own row is damaged fires nothing, so it reads as paused, and its
    Handle can only end it.
    """

    if isinstance(record, StoredRowInvalid):
        return {
            "subscription_id": record.key,
            "source": None,
            "action": None,
            "status": EventSubscriptionStatus.PAUSED.value,
            "fire_count": rows.count(EVENT_OCCURRENCE, "subscription", record.key),
        }
    action = readable_action(rows, record.subscription.action)
    return {
        **_row(
            record.subscription,
            None if isinstance(action, StoredRowInvalid) else action,
        ),
        "status": record.status.value,
        "fire_count": record.fire_count,
    }


def subscription_list_row(
    rows: RowReader, record: EventSubscriptionRecord
) -> JsonObject:
    """One row of ``events.list_subscriptions()``."""

    action = readable_action(rows, record.subscription.action)
    return {
        **({"unreadable": str(action)} if isinstance(action, StoredRowInvalid) else {}),
        **subscription_handle_row(rows, record),
        "origin": record.subscription.origin.value,
        "name": record.subscription.name,
    }


def action_program(action: EventFunctionAction) -> str:
    """The program one firing's CodeRun runs: call the action with the event.

    Bind the registered definition locally so it can read the shared namespace
    without replacing a later definition there.
    """

    return (
        "async def _perdura_action():\n"
        f"{indent(action.code.rstrip(), '    ')}\n"
        f"    return await {action.name}(args['event'])\n"
        "await globals().pop('_perdura_action')()\n"
    )


# The action a storage upgrade leaves on a subscription it cancelled, because
# nothing runs what the subscription ran. Calling it prints what that was.
CANCELLED_COMMAND_ACTION = "perdura_cancelled_command"


def canonical_action_program(action: EventFunctionAction) -> str:
    """The program as the sandbox runs it and history shows it.

    CodeRuns of firings name their function and are read through this, so its
    text is part of what a store says.
    """

    program = action_program(action)
    parsed = parse_agent_code(program)
    return parsed.canonical_code if parsed.error is None else program


def unreadable_row_program(damage: StoredRowInvalid) -> str:
    """Code that says why a subscription paused: it cannot read a row it needs."""

    if damage.kind == SUBSCRIPTION.name:
        said = (
            f"This subscription is stored damaged and fires nothing: {damage}. "
            "What it watched and ran is not known any more, so it cannot be "
            f"resumed. me.get({damage.key!r}).unsubscribe() removes it; then "
            "subscribe again."
        )
        return f"raise RuntimeError({said!r})\n"
    what = (
        "its function"
        if damage.kind == EVENT_ACTION.name
        else "one of its firings that waits"
    )
    said = (
        f"This subscription paused because {what} is stored damaged: {damage}. "
        "Its firings that wait are kept. Once the row is repaired, resume() runs "
        "them. Without a repair, unsubscribe() and subscribe again."
    )
    return f"raise RuntimeError({said!r})\n"


def cancelled_commands_program(
    rows: RowReader,
) -> tuple[tuple[SubscriptionId, ...], str] | None:
    """The subscriptions an upgrade cancelled, and code that names them once."""

    cancelled = tuple(
        (record.subscription.subscription_id, action.code)
        for record in sound_subscriptions(rows, RowPage())
        if record.cancelled
        and isinstance(
            action := readable_action(rows, record.subscription.action),
            EventFunctionAction,
        )
        and action.name == CANCELLED_COMMAND_ACTION
    )
    if not cancelled:
        return None
    stated = "".join(
        f"{code.rstrip()}\nawait {CANCELLED_COMMAND_ACTION}(None)\n"
        for _, code in cancelled
    )
    request = (
        f"An update cancelled {len(cancelled)} event subscription(s) of yours, "
        "because a subscription no longer runs a command by itself. The output "
        "of this code names each one with its schedule and its original "
        "command; events.list_subscriptions() keeps them under status "
        "'cancelled'. Subscribe again, with an async action function that runs "
        "the command, for each one still wanted, or tell the person."
    )
    return (
        tuple(subscription_id for subscription_id, _ in cancelled),
        f"{stated}raise NeedsDecision({request!r})\n",
    )


__all__ = [
    "CANCELLED_COMMAND_ACTION",
    "PERSONAL_EVENT_SOURCES",
    "action_program",
    "cancelled_commands_program",
    "canonical_action_program",
    "held_action",
    "missing_action",
    "readable_action",
    "refuse_personal_source",
    "subscription_handle_row",
    "subscription_list_row",
    "subscription_row",
    "unreadable_row_program",
]
