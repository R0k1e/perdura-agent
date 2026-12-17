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
    MaintainedContextHistory,
    MaintenanceEdit,
    MaintenanceEntry,
    is_idle_maintenance,
)
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict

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


def prepare_maintenance_history(state: ContextState) -> MaintainedContextHistory | None:
    previous = state.maintained_history
    owner = context_endpoint_id(state.record.context_id)
    if previous is not None:
        channel = previous.channel_id
    elif state.communication.messages:
        channel = state.communication.messages[-1].channel_id
    else:
        return None
    entries: list[MaintenanceEntry] = []
    boundary = None
    for message in reversed(state.communication.messages):
        if message.channel_id != channel:
            continue
        if boundary is None:
            boundary = message.message_id
        if previous is not None and message.message_id == previous.through_message_id:
            break
        if isinstance(message.content, TextMessageContent):
            role = "Assistant" if message.sender_endpoint_id == owner else "User"
            entries.append(
                MaintenanceEntry(
                    id=str(message.message_id),
                    text=f"{role}: {message.content.text}"[:24000],
                    sources=(message.message_id,),
                )
            )
            if len(entries) == 128:
                break
    if boundary is None:
        return None
    if previous is None:
        older = MaintenanceEdit(standing_context=(), history=())
    elif previous.edit is not None:
        older = previous.edit
    else:
        older = MaintenanceEdit(
            standing_context=(),
            history=tuple(
                MaintenanceEntry(id=f"legacy-{index}", text=entry)
                for index, entry in enumerate(previous.entries)
                if entry
            ),
        )
    used = {entry.id for entry in (*older.standing_context, *older.history)}
    new: list[MaintenanceEntry] = []
    for entry in reversed(entries):
        entry_id = entry.id
        suffix = 0
        while entry_id in used:
            suffix += 1
            entry_id = f"{entry.id}-{suffix}"
        used.add(entry_id)
        new.append(entry.model_copy(update={"id": entry_id}))
    return MaintainedContextHistory(
        revision=1 if previous is None else previous.revision + 1,
        channel_id=channel,
        through_message_id=boundary,
        edit=MaintenanceEdit(
            standing_context=older.standing_context,
            history=(*older.history, *new)[-128:],
        ),
    )


def apply_maintained_history(
    state: ContextState, history: MaintainedContextHistory
) -> ContextState:
    previous = state.maintained_history
    if history.revision != (1 if previous is None else previous.revision + 1):
        raise ContextCommandRefused("Maintenance read an outdated history revision")
    positions = {
        message.message_id: index
        for index, message in enumerate(state.communication.messages)
        if message.channel_id == history.channel_id
    }
    boundary = positions.get(history.through_message_id)
    if boundary is None or (
        previous is not None
        and (
            previous.channel_id != history.channel_id
            or positions.get(previous.through_message_id, boundary + 1) > boundary
        )
    ):
        raise ContextCommandRefused(
            "Maintenance requires a current conversation boundary"
        )
    if history.edit is not None and any(
        positions.get(source, boundary + 1) > boundary
        for entry in (*history.edit.standing_context, *history.edit.history)
        for source in entry.sources
    ):
        raise ContextCommandRefused(
            "Maintenance sources must belong to its frozen conversation range"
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
