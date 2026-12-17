"""Commit editable history while preserving the canonical conversation."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message, MessageMeta, RuntimeMessageSource
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.run.maintenance_round import (
    MAINTENANCE_HISTORY_LIMIT,
    MaintainedContextHistory,
    MaintenanceChannelBoundary,
    MaintenanceEdit,
    MaintenanceEntry,
    MaintenanceHistoryPage,
    is_idle_maintenance,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    MessageId,
    OccurredAt,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, ValidationError

COMMIT_MAINTAINED_HISTORY = CommandName("context.maintenance.commit_history")
MAINTAINED_HISTORY_COMMITTED = parse_message_name(
    "context.maintenance.history_committed"
)


class CommitMaintainedHistory(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    history: MaintainedContextHistory
    message_id: MessageId
    occurred_at: OccurredAt
    source: RuntimeMessageSource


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


def prepare_maintenance_history(state: ContextState) -> MaintainedContextHistory | None:
    previous = state.maintained_history
    owner = context_endpoint_id(state.record.context_id)
    if not state.communication.messages:
        return None
    older = _retained_edit(previous)
    positions = {
        message.message_id: index
        for index, message in enumerate(state.communication.messages)
    }
    boundaries = (
        {}
        if previous is None
        else {
            item.channel_id: item.through_message_id for item in previous.boundaries()
        }
    )
    previous_positions = {
        channel: positions[message_id] for channel, message_id in boundaries.items()
    }
    has_unreviewed_text = any(
        isinstance(message.content, TextMessageContent)
        and index > previous_positions.get(message.channel_id, -1)
        for index, message in enumerate(state.communication.messages)
    )
    start = 0 if previous is None else previous.next_history_start
    if start >= len(older.history):
        start = 0
    retained_capacity = (
        MAINTENANCE_HISTORY_LIMIT // 2
        if has_unreviewed_text
        else MAINTENANCE_HISTORY_LIMIT
    )
    stop = min(len(older.history), start + retained_capacity)
    page = older.history[start:stop]
    used = {entry.id for entry in (*older.standing_context, *older.history)}
    new: list[MaintenanceEntry] = []
    capacity = MAINTENANCE_HISTORY_LIMIT - len(page)
    for index, message in enumerate(state.communication.messages):
        channel = message.channel_id
        if index <= previous_positions.get(channel, -1):
            continue
        if isinstance(message.content, TextMessageContent):
            if len(new) == capacity:
                break
            entry_id = str(message.message_id)
            suffix = 0
            while entry_id in used:
                suffix += 1
                entry_id = f"{message.message_id}-{suffix}"
            used.add(entry_id)
            role = "Assistant" if message.sender_endpoint_id == owner else "User"
            new.append(
                MaintenanceEntry(
                    id=entry_id,
                    text=f"{role}: {message.content.text}"[:24000],
                    sources=(message.message_id,),
                    channel_id=channel,
                )
            )
        boundaries[channel] = message.message_id
    latest = state.communication.messages[
        max(positions[message_id] for message_id in boundaries.values())
    ]
    return MaintainedContextHistory(
        revision=1 if previous is None else previous.revision + 1,
        channel_id=latest.channel_id,
        through_message_id=latest.message_id,
        channel_boundaries=tuple(
            MaintenanceChannelBoundary(channel_id=channel, through_message_id=through)
            for channel, through in sorted(boundaries.items())
        ),
        edit=MaintenanceEdit(
            standing_context=older.standing_context,
            history=(*page, *new),
        ),
        page=MaintenanceHistoryPage(start=start, stop=stop),
    )


def apply_maintained_history(
    state: ContextState, history: MaintainedContextHistory
) -> ContextState:
    previous = state.maintained_history
    if history.revision != (1 if previous is None else previous.revision + 1):
        raise ContextCommandRefused("Maintenance read an outdated history revision")
    positions = {
        message.message_id: (message.channel_id, index)
        for index, message in enumerate(state.communication.messages)
    }
    advanced: dict[ChannelId, int] = {}
    for boundary in history.boundaries():
        placed = positions.get(boundary.through_message_id)
        if placed is None or placed[0] != boundary.channel_id:
            raise ContextCommandRefused(
                "Maintenance requires current conversation boundaries"
            )
        advanced[boundary.channel_id] = placed[1]
    if previous is not None:
        for boundary in previous.boundaries():
            placed = positions.get(boundary.through_message_id)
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
                placed = positions.get(source)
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


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    if not isinstance(data, CommitMaintainedHistory) or not isinstance(
        state, ContextState
    ):
        raise ValueError("Expected a Context Maintenance history command")
    run = state.run(data.run_id)
    if (
        state.record.lifecycle is not ContextLifecycle.OPEN
        or run.phase not in {RunPhase.QUEUED, RunPhase.RUNNING}
        or not is_idle_maintenance(run.invocation)
    ):
        raise ContextCommandRefused(
            "Editable history requires an active Maintenance execution"
        )
    apply_maintained_history(state, data.history)
    return (
        Message(
            meta=MessageMeta(
                id=data.message_id,
                name=MAINTAINED_HISTORY_COMMITTED,
                at=data.occurred_at,
                source=data.source,
            ),
            data=data.history,
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if not isinstance(state, ContextState) or not isinstance(
        message.data, MaintainedContextHistory
    ):
        raise ValueError("Expected a Context Maintenance history fact")
    return apply_maintained_history(state, message.data)


def maintained_history_command() -> CommandDefinition:
    return CommandDefinition(
        name=COMMIT_MAINTAINED_HISTORY,
        actor_scope=ActorScope.CONTEXT,
        input_model=CommitMaintainedHistory,
        fingerprint_projector=default_fingerprint_projector(CommitMaintainedHistory),
        authorizer=lambda data, state: isinstance(data, CommitMaintainedHistory)
        and isinstance(state, ContextState),
        decision=_decide,
        emitted_message_names=(MAINTAINED_HISTORY_COMMITTED,),
    )


def maintained_history_message() -> MessageDefinition:
    return MessageDefinition(
        name=MAINTAINED_HISTORY_COMMITTED,
        scope=MessageScope.CONTEXT,
        payload=MaintainedContextHistory,
        schema_version=SchemaVersion(1),
        reducer=_reduce,
    )
