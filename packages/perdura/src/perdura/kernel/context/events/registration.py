"""Rules and result rows every subscription registration path shares."""

from __future__ import annotations

from textwrap import indent

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSourceKind,
    EventSubscription,
    RuntimeEventSourceSpec,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.events.models import EventSubscriptionRecord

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


def subscription_row(subscription: EventSubscription) -> JsonObject:
    """What a registration returns: the subscription as it was committed."""

    return {
        "subscription_id": str(subscription.subscription_id),
        "source": subscription.source.model_dump(mode="json"),
        "action": None
        if subscription.action is None
        else subscription.action.model_dump(mode="json"),
        "notify": subscription.notify.value,
    }


def subscription_list_row(record: EventSubscriptionRecord) -> JsonObject:
    """One row of ``events.list_subscriptions()``."""

    return {
        **subscription_row(record.subscription),
        "status": record.status.value,
        "fire_count": record.fire_count,
        "origin": record.subscription.origin.value,
        "name": record.subscription.name,
    }


def action_program(action: EventFunctionAction) -> str:
    """The program one firing's CodeRun runs: call the action with the event.

    The Agent's namespace normally still holds the function. When it does
    not, as after its process was rebuilt, the registered definition defines
    it again first.
    """

    return (
        f"if {action.name!r} not in globals():\n"
        f"{indent(action.code.rstrip(), '    ')}\n"
        f"await {action.name}(args['event'])\n"
    )


__all__ = [
    "PERSONAL_EVENT_SOURCES",
    "action_program",
    "refuse_personal_source",
    "subscription_list_row",
    "subscription_row",
]
