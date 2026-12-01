"""The one builder of a WorkItem's after-state.

A nonterminal WorkItem mutation returns what the handle's own declared state projection
shows after the change: the same bounded, clipped fields `[Handles]` and
`state()` already state, so the returned dict, the mailbox row and `state()`
cannot disagree. Terminal results extend it with current active Context subscriptions.
Its Shape, ``WorkItemHandleStateDict``, is derived from that same projection
(``perdura.abi.tool.projection_shape.handle_state_shape``); the descriptions
below document its keys. This module takes a `BaseHandle` and imports neither
`work_handle.py` nor `work_handle_tools.py`, so both import it without a cycle.
"""

from __future__ import annotations

from perdura.abi.context_observation import (
    ContextSubscriptionObservation,
    subscription_line,
)
from perdura.abi.json import JsonObject
from perdura.abi.tool.handle import BaseHandle, project_local_handle_state
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class WorkItemTerminalSubscriptions(BaseModel):
    """The additional observation returned by a terminal Work mutation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    active_subscriptions: tuple[str, ...]


WORK_ITEM_STATE_FIELD_DESCRIPTIONS: tuple[tuple[str, str], ...] = (
    ("phase", "ready, active, completed, or cancelled."),
    ("goal", "The goal."),
    ("done_when", "The done_when sentence, stored as a one-element list."),
    (
        "wait",
        "The registered wait, when one is held; right after a wait registration that "
        "replaced a held wait, followed by the wait it replaced.",
    ),
    ("refs", "The first three cited messages, when any."),
    ("ref_count", "How many messages the item cites."),
    (
        "result",
        "The latest result this item's complete recorded, when any: version, title, files, at and attachments. Pass attachments to files= on an outgoing message to attach the exact delivered files.",
    ),
)
WORK_ITEM_ALWAYS_PRESENT: tuple[str, ...] = ("phase",)


def work_item_state(handle: BaseHandle) -> JsonObject:
    """The plain dict a WorkItem mutation returns, read after the handle applied it."""

    return project_local_handle_state(handle).details


def work_item_terminal_result(
    handle: BaseHandle,
    active_subscriptions: tuple[ContextSubscriptionObservation, ...],
) -> JsonObject:
    """Extend the item's existing projection with its current subscriptions."""

    observation = WorkItemTerminalSubscriptions(
        active_subscriptions=tuple(
            subscription_line(row) for row in active_subscriptions
        )
    )
    payload = _JSON_OBJECT.validate_python(observation.model_dump(mode="json"))
    return {**work_item_state(handle), **payload}


__all__ = [
    "WORK_ITEM_ALWAYS_PRESENT",
    "WORK_ITEM_STATE_FIELD_DESCRIPTIONS",
    "WorkItemTerminalSubscriptions",
    "work_item_state",
    "work_item_terminal_result",
]
