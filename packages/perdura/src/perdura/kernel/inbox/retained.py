"""Read the deliveries the Inbox keeps for retained Runs.

A Run recorded before native execution was given its inputs through
deliveries. Native execution gives none; these reads answer only for those
retained Runs, and for an input no such Run holds they answer nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
    from perdura.kernel.run.inbox_models import RunInboxDelivery
    from perdura.primitive.identities import LogPosition, MessageId, RunId


def retained_run_consumed(state: ContextState, message_id: MessageId) -> bool:
    """Whether a retained Run consumed this input."""

    return state.inbox.has_consumed(message_id)


def consumed_retained_inputs(state: ContextState) -> frozenset[MessageId]:
    """Every input a retained Run's delivery records as consumed."""

    return frozenset(
        item.message_id
        for item in state.inbox.deliveries
        if item.phase is RunInboxDeliveryPhase.CONSUMED
    )


def retained_deliveries_of_message(
    state: ContextState, message_id: MessageId
) -> tuple[RunInboxDelivery, ...]:
    """Every retained Run's delivery of one input, in log order."""

    return state.inbox.deliveries_of_message(message_id)


def retained_deliveries_of_run(
    state: ContextState, run_id: RunId
) -> tuple[RunInboxDelivery, ...]:
    """Every delivery one retained Run was given, in log order."""

    return state.inbox.deliveries_of_run(run_id)


def retained_deliveries_at(
    state: ContextState, position: LogPosition
) -> tuple[RunInboxDelivery, ...]:
    """The deliveries recorded at exactly this log position."""

    return state.inbox.deliveries_at_log_position(position)


def unread_retained_deliveries(
    state: ContextState,
) -> tuple[tuple[int, RunInboxDelivery], ...]:
    """Each input no retained Run consumed, through its first delivery.

    With where each stands among the deliveries, in log order.
    """

    return state.inbox.unread_first_deliveries()


def retained_delivery(
    state: ContextState, run_id: RunId, message_id: MessageId
) -> RunInboxDelivery | None:
    """One retained Run's delivery of one input, if it was given."""

    position = state.inbox.delivery_position(run_id, message_id)
    return None if position is None else state.inbox.deliveries[position]


def retained_delivery_position(
    state: ContextState, run_id: RunId, message_id: MessageId
) -> int | None:
    """Where one retained Run's delivery of one input stands, if it was given."""

    return state.inbox.delivery_position(run_id, message_id)


def first_retained_delivery(
    state: ContextState, message_id: MessageId
) -> RunInboxDelivery | None:
    """The first delivery of one input in log order, if a retained Run had one."""

    return state.inbox.first_delivery(message_id)


def retained_message_positions(
    state: ContextState, message_id: MessageId
) -> tuple[tuple[int, RunInboxDelivery], ...]:
    """Every delivery of one input, with where each stands."""

    return state.inbox.message_positions(message_id)


def pending_retained_deliveries(
    state: ContextState, run_id: RunId
) -> tuple[RunInboxDelivery, ...]:
    """Every delivery still owed to one retained Run."""

    return state.inbox.pending(run_id)


__all__ = [
    "consumed_retained_inputs",
    "first_retained_delivery",
    "pending_retained_deliveries",
    "retained_deliveries_at",
    "retained_deliveries_of_message",
    "retained_deliveries_of_run",
    "retained_delivery",
    "retained_delivery_position",
    "retained_message_positions",
    "retained_run_consumed",
    "unread_retained_deliveries",
]
