"""Tell the Agent once of an input whose stored row does not read.

A damaged input starts nothing, and whoever sent it may write nothing more. So
the runtime records one notice for it, an input that wakes the Agent, which
decides whether to write to them. The identity of the notice comes from the
damaged input: the notice that is stored says that this input was told, also
after a restart of the Host.
"""

from __future__ import annotations

from typing import Final

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import MessageSource
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import INPUT, ContextTransaction, context_of
from perdura.kernel.inbox.claims import receive_own_fact
from perdura.kernel.inbox.damaged_inputs import channel_of_lost_input, lost_inputs
from perdura.kernel.inbox.request_source import (
    InputFact,
    RequestSource,
    RequestSourceKind,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict

NOTICE_LOST_INPUT: Final[CommandName] = CommandName("inbox.notice_unreadable")
INPUT_UNREADABLE: Final[MessageName] = parse_message_name("inbox.input_unreadable")


class InputUnreadable(InputFact):
    """The stored row of one input does not read, and nothing had answered it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    input_id: MessageId
    channel_id: ChannelId | None

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(kind=RequestSourceKind.LOST_INPUT, key=str(self.input_id))


class NoticeLostInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    input_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def notice_command_id(context_id: ContextId, input_id: str) -> CommandId:
    return CommandId(
        derive_intent_digest(str(NOTICE_LOST_INPUT), str(context_id), input_id)
    )


def untold_inputs(rows: RowReader) -> tuple[StoredRowInvalid, ...]:
    """Each damaged input nothing took, of which the Agent was not told.

    A damaged notice does not count, or each would ask for the next.
    """

    context_id = context_of(rows).context_id
    return tuple(
        damage
        for damage in lost_inputs(rows)
        if (number := rows.number(INPUT, damage.key)) is not None
        and rows.found_by(INPUT, number, "unclaimed") is not None
        and rows.found_by(INPUT, number, "name") != INPUT_UNREADABLE
        and rows.number(
            INPUT,
            str(derive_message_id(notice_command_id(context_id, damage.key), 0)),
        )
        is None
    )


def notice_lost_input(tx: ContextTransaction, data: NoticeLostInput) -> None:
    context = tx.context
    damage = next(
        (item for item in untold_inputs(tx) if item.key == str(data.input_id)), None
    )
    if (
        data.context_id != context.context_id
        or context.lifecycle is not ContextLifecycle.OPEN
        or damage is None
    ):
        raise ContextCommandRefused("The notice names no lost input that is untold")
    lost = InputUnreadable(
        context_id=context.context_id,
        input_id=data.input_id,
        channel_id=channel_of_lost_input(tx, damage),
    )
    tx.fact(
        derive_message_id(notice_command_id(context.context_id, damage.key), 0),
        INPUT_UNREADABLE,
        lost,
        at=data.occurred_at,
        source=data.source,
    )
    receive_own_fact(tx, lost)


LOST_INPUT_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    NOTICE_LOST_INPUT: row_command(NoticeLostInput, notice_lost_input)
}


__all__ = [
    "INPUT_UNREADABLE",
    "LOST_INPUT_COMMANDS",
    "NOTICE_LOST_INPUT",
    "InputUnreadable",
    "NoticeLostInput",
    "notice_command_id",
    "untold_inputs",
]
