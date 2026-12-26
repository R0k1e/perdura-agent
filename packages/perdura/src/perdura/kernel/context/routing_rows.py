"""Record where the router sent one input, or why it could not."""

from __future__ import annotations

from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.routing import INPUT_ROUTED, ROUTE_INPUT, RouteInput
from perdura.kernel.context.rows import INPUT, ContextTransaction
from perdura.kernel.inbox.claims import take_past_agent
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName


def route_input(tx: ContextTransaction, data: RouteInput) -> None:
    """Take the input for the Agent it was sent to.

    A route that failed is recorded with its reason and leaves the input to
    this Agent.
    """

    routed = data.routed
    entry = next(
        (
            entry
            for entry in tx.where(INPUT, "source", str(routed.input_message_id))
            if entry.claimed_by is None and not entry.ended
        ),
        None,
    )
    if entry is None:
        raise ContextCommandRefused("The input has already been taken")
    if routed.refused is None:
        take_past_agent(
            tx,
            entry,
            InputClaim(
                kind=InputClaimKind.ROUTED, consumer_id=str(routed.target_context_id)
            ),
        )
    tx.fact(
        data.message_id, INPUT_ROUTED, routed, at=data.occurred_at, source=data.source
    )


ROUTING_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    ROUTE_INPUT: row_command(RouteInput, route_input),
}


__all__ = ["ROUTING_COMMANDS"]
