"""Open a new Context, and start what its creation asked for.

A Context's store begins with one row that names what it was provisioned as.
Opening it, once, gives it its conversations. An external creation then
activates it, once, with the Skills it starts with. Neither fact is an input
of the Inbox: the instructions of the Context are what its first Inference
answers.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.channel_rows import open_own_channels
from perdura.kernel.context.commands import (
    OPEN_CONTEXT,
    ContextCommandRefused,
    OpenContext,
)
from perdura.kernel.context.creation import (
    ACTIVATE_CONTEXT_CREATION,
    AGENT_NOT_CREATED,
    CONTEXT_CREATION_ACTIVATED,
    REPORT_AGENT_NOT_CREATED,
    ActivateContextCreation,
    ContextCreationActivated,
    ReportAgentNotCreated,
)
from perdura.kernel.context.messages import CONTEXT_OPENED, ContextOpened
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.inbox.claims import receive_own_fact
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName


def open_context(tx: ContextTransaction, data: OpenContext) -> None:
    """Open the Context its provisioning named, with its own conversations."""

    context = tx.context
    if (
        data.context_id != context.context_id
        or data.provisioning_message_id != context.provisioning_message_id
    ):
        raise ValueError("Context opening must acknowledge its own provisioning intent")
    if context.opened_message_id is not None:
        raise ValueError("Context is already opened")
    open_own_channels(tx, data)
    responsible = context_endpoint_id(context.context_id)
    tx.put(
        context.model_copy(
            update={
                "opened_message_id": data.message_id,
                "responsible_endpoint_id": responsible,
            }
        )
    )
    tx.fact(
        data.message_id,
        CONTEXT_OPENED,
        ContextOpened(
            context_id=context.context_id,
            provisioning_message_id=data.provisioning_message_id,
            responsible_endpoint_id=responsible,
        ),
        at=data.occurred_at,
        source=data.source,
    )


def activate_creation(tx: ContextTransaction, data: ActivateContextCreation) -> None:
    """Make the prepared creation the first thing the Context answers."""

    context = tx.context
    if (
        data.context_id != context.context_id
        or data.provisioning_message_id != context.provisioning_message_id
        or context.opened_message_id is None
        or context.lifecycle is not ContextLifecycle.OPEN
    ):
        raise ValueError("Creation is activated in the open Context it provisioned")
    if context.creation_message_id is not None:
        raise ContextCommandRefused("Context creation is already activated")
    tx.put(
        context.model_copy(
            update={
                "creation_message_id": data.message_id,
                "creation_occurred_at": data.occurred_at,
                "creation_skills": data.initial_skills,
            }
        )
    )
    tx.fact(
        data.message_id,
        CONTEXT_CREATION_ACTIVATED,
        ContextCreationActivated(
            context_id=context.context_id,
            provisioning_message_id=data.provisioning_message_id,
            initial_skills=data.initial_skills,
        ),
        at=data.occurred_at,
        source=data.source,
    )


def report_agent_not_created(
    tx: ContextTransaction, data: ReportAgentNotCreated
) -> None:
    """Tell the Context that an Agent below it could not be created."""

    if tx.context.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("A Context that is not open is told nothing")
    tx.fact(
        data.message_id,
        AGENT_NOT_CREATED,
        data.agent,
        at=data.occurred_at,
        source=data.source,
    )
    receive_own_fact(tx, data.agent)


CREATION_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    OPEN_CONTEXT: row_command(OpenContext, open_context),
    ACTIVATE_CONTEXT_CREATION: row_command(ActivateContextCreation, activate_creation),
    # One Agent is told of once, whatever a later start finds as the reason.
    REPORT_AGENT_NOT_CREATED: row_command(
        ReportAgentNotCreated,
        report_agent_not_created,
        lambda data: str(data.agent.context_id),
    ),
}


__all__ = ["CREATION_COMMANDS"]
