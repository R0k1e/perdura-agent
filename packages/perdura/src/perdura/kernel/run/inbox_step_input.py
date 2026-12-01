"""Reserve and settle the exact input deliveries of a native Step."""

from __future__ import annotations

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepFailureOrigin,
)
from perdura.kernel.run.inbox_models import RunInboxDelivery, RunInboxState
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import MessageId

TERMINAL_STEP_MESSAGES = frozenset({STEP_EXIT_RECORDED})


def reserve_step_input(inbox: RunInboxState, started: StepProjection) -> RunInboxState:
    replacements: dict[int, RunInboxDelivery] = {}
    for message_id in started.inbox_message_ids:
        position = inbox.delivery_position(started.run_id, message_id)
        if position is None:
            raise ValueError("Step input has no pending Run delivery")
        delivery = inbox.deliveries[position]
        if delivery.phase is not RunInboxDeliveryPhase.PENDING:
            raise ValueError("Step input is not pending")
        replacements[position] = delivery.model_copy(
            update={
                "phase": RunInboxDeliveryPhase.RESERVED,
                "reserved_by_step_id": started.step_id,
            }
        )
    return inbox.with_deliveries_replaced(replacements)


def consume_message_deliveries(
    inbox: RunInboxState, message_id: MessageId
) -> RunInboxState:
    return inbox.with_deliveries_replaced(
        {
            position: delivery.model_copy(
                update={"phase": RunInboxDeliveryPhase.CONSUMED}
            )
            for position, delivery in inbox.message_positions(message_id)
            if delivery.phase is RunInboxDeliveryPhase.PENDING
        }
    )


def settle_step_input(inbox: RunInboxState, message: Message) -> RunInboxState:
    payload = require_closed_frozen_model_instance(
        message.data, model_type=StepExitRecorded, location="run.inbox.step_exit"
    )
    terminal = payload.terminal
    requeued = (
        terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        and terminal.interruption is not None
        and terminal.interruption.inbox_disposition
        is InterruptedInboxDisposition.REQUEUED
    )
    phase = (
        RunInboxDeliveryPhase.PENDING if requeued else RunInboxDeliveryPhase.CONSUMED
    )
    return inbox.with_deliveries_replaced(
        {
            position: delivery.model_copy(
                update={"phase": phase, "reserved_by_step_id": None}
            )
            for position, delivery in inbox.reserved_positions(payload.step_id)
            if delivery.run_id == payload.run_id
        }
    )
