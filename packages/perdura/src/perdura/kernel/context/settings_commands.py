"""Versioned local Context settings on the canonical command and fact mechanism."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator

CHANGE_CONTEXT_SETTINGS = CommandName("context.change_settings")
CONTEXT_SETTINGS_CHANGED = parse_message_name("context.settings_changed")


class ContextSettingsChanged(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)
    settings: ExecutionSettings


class ChangeContextSettings(ContextSettingsChanged):
    fields: tuple[str, ...] | None = None
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource

    @field_validator("fields")
    @classmethod
    def _known_patch_fields(
        cls, value: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        if value is None:
            return None
        if not value or len(set(value)) != len(value):
            raise ValueError("Settings patch requires unique nonempty fields")
        if set(value) - ExecutionSettings.model_fields.keys():
            raise ValueError("Unknown Context setting patch field")
        return tuple(sorted(value))


def _state(state: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.settings.state"
    )


def _request(data: BaseModel) -> ChangeContextSettings:
    return require_closed_frozen_model_instance(
        data, model_type=ChangeContextSettings, location="context.settings.input"
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    request = _request(data)
    context = _state(state)
    return (
        request.context_id == context.record.context_id
        and context.record.opened_message_id is not None
        and context.record.lifecycle is ContextLifecycle.OPEN
    )


def _apply(context: ContextState, payload: ContextSettingsChanged) -> ContextState:
    record = context.record
    if payload.context_id != record.context_id:
        raise ContextCommandRefused("Settings edit targets another Context")
    if payload.expected_revision != record.revision:
        raise ContextCommandRefused("Context settings revision is stale")
    declarations = revalidate_replaced_nodes(
        record.declarations.model_copy(update={"settings": payload.settings}),
        previous=record.declarations,
        model_type=ContextDeclarations,
        location="context.settings.declarations",
    )
    return context.model_copy(
        update={
            "record": record.model_copy(
                update={"declarations": declarations, "revision": record.revision + 1}
            )
        }
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    request = _request(data)
    owner = _state(state)
    settings = request.settings
    if request.fields is not None:
        previous = owner.record.declarations.settings
        settings = revalidate_replaced_nodes(
            previous.model_copy(
                update={name: getattr(settings, name) for name in request.fields}
            ),
            previous=previous,
            model_type=ExecutionSettings,
            location="context.settings.patch",
        )
    payload = ContextSettingsChanged(
        context_id=request.context_id,
        expected_revision=request.expected_revision,
        settings=settings,
    )
    try:
        _apply(owner, payload)
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error
    return (
        Message(
            meta=MessageMeta(
                id=request.message_id,
                name=CONTEXT_SETTINGS_CHANGED,
                at=request.occurred_at,
                source=request.source,
            ),
            data=payload,
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if message.meta.name != CONTEXT_SETTINGS_CHANGED:
        raise ValueError("Context settings reducer received another fact")
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextSettingsChanged,
        location="context.settings.fact",
    )
    return _apply(_state(state), payload)


def settings_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=CHANGE_CONTEXT_SETTINGS,
            actor_scope=ActorScope.CONTEXT,
            input_model=ChangeContextSettings,
            fingerprint_projector=default_fingerprint_projector(ChangeContextSettings),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(CONTEXT_SETTINGS_CHANGED,),
        ),
    )


def settings_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=CONTEXT_SETTINGS_CHANGED,
            scope=MessageScope.CONTEXT,
            payload=ContextSettingsChanged,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )
