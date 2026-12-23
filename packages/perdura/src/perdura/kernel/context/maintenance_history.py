"""Replay the Maintenance revisions an earlier native runtime committed.

Those revisions are no longer written: Maintenance now edits the context
sections. A Context that committed one still replays it, and its sections
seed their standing context and history from the latest revision.
"""

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.run.maintenance_round import (
    MAINTENANCE_HISTORY_LIMIT,
    MaintainedContextHistory,
    MaintenanceEdit,
    MaintenanceEntry,
)
from perdura.primitive.identities import (
    ChannelId,
    MessageId,
    SchemaVersion,
)
from pydantic import BaseModel, ValidationError

MAINTAINED_HISTORY_COMMITTED = parse_message_name(
    "context.maintenance.history_committed"
)


def _retained_edit(previous: MaintainedContextHistory | None) -> MaintenanceEdit:
    if previous is None:
        older = MaintenanceEdit(standing_context=(), history=())
    elif previous.edit is not None:
        older = previous.edit
        if not previous.channel_boundaries:
            older = MaintenanceEdit(
                standing_context=tuple(
                    entry.model_copy(update={"channel_id": previous.channel_id})
                    for entry in older.standing_context
                ),
                history=tuple(
                    entry.model_copy(update={"channel_id": previous.channel_id})
                    for entry in older.history
                ),
            )
    else:
        older = MaintenanceEdit(
            standing_context=(),
            history=tuple(
                MaintenanceEntry(
                    id=f"legacy-{index}", text=entry, channel_id=previous.channel_id
                )
                for index, entry in enumerate(previous.entries)
                if entry
            ),
        )
    return older


def apply_maintained_history(
    state: ContextState, history: MaintainedContextHistory
) -> ContextState:
    previous = legacy_steps.maintained_history(state)
    if history.revision != (1 if previous is None else previous.revision + 1):
        raise ContextCommandRefused("Maintenance read an outdated history revision")
    communication = state.communication

    def placed_at(message_id: MessageId) -> tuple[ChannelId, int] | None:
        # Each Message is looked up by identity; none of the others is read.
        posted = communication.find_message(message_id)
        if posted is None:
            return None
        return posted.channel_id, communication.message_order(message_id)

    advanced: dict[ChannelId, int] = {}
    for boundary in history.boundaries():
        placed = placed_at(boundary.through_message_id)
        if placed is None or placed[0] != boundary.channel_id:
            raise ContextCommandRefused(
                "Maintenance requires current conversation boundaries"
            )
        advanced[boundary.channel_id] = placed[1]
    if previous is not None:
        for boundary in previous.boundaries():
            placed = placed_at(boundary.through_message_id)
            if placed is None or advanced.get(boundary.channel_id, -1) < placed[1]:
                raise ContextCommandRefused(
                    "Maintenance cannot retreat from a committed boundary"
                )
    if history.edit is not None:
        for entry in (*history.edit.standing_context, *history.edit.history):
            channel = entry.channel_id
            if channel is None and not history.channel_boundaries:
                channel = history.channel_id
            for source in entry.sources:
                placed = placed_at(source)
                if (
                    placed is None
                    or placed[0] != channel
                    or placed[1] > advanced.get(placed[0], -1)
                ):
                    raise ContextCommandRefused(
                        "Maintenance sources must belong to the entry's frozen channel range"
                    )
            if channel is not None and channel not in advanced:
                raise ContextCommandRefused(
                    "Maintenance entry references an unfrozen channel"
                )
    if history.page is not None:
        page = history.page
        edit = history.edit
        previous_history = _retained_edit(previous).history
        if (
            edit is None
            or len(edit.history) > MAINTENANCE_HISTORY_LIMIT
            or page.stop > len(previous_history)
        ):
            raise ContextCommandRefused(
                "Maintenance page exceeds its retained revision"
            )
        try:
            merged = MaintenanceEdit(
                standing_context=edit.standing_context,
                history=(
                    *previous_history[: page.start],
                    *edit.history,
                    *previous_history[page.stop :],
                ),
            )
        except ValidationError as error:
            raise ContextCommandRefused(
                "Maintenance entry IDs must remain unique outside the edited page"
            ) from error
        history = history.model_copy(
            update={
                "edit": merged,
                "page": None,
                "next_history_start": page.start + len(edit.history),
            }
        )
    return state.model_copy(update={"maintained_history": history})


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if not isinstance(state, ContextState) or not isinstance(
        message.data, MaintainedContextHistory
    ):
        raise ValueError("Expected a Context Maintenance history fact")
    return apply_maintained_history(state, message.data)


def maintained_history_message() -> MessageDefinition:
    return MessageDefinition(
        name=MAINTAINED_HISTORY_COMMITTED,
        scope=MessageScope.CONTEXT,
        payload=MaintainedContextHistory,
        schema_version=SchemaVersion(1),
        reducer=_reduce,
    )
