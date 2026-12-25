"""Definition factories for installing the pure communication domain."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Protocol

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CLOSE_CHANNEL,
    CREATE_CHANNEL,
    REMOVE_MEMBER,
    RENAME_CHANNEL,
    AddChannelMember,
    CloseChannel,
    CreateChannel,
    RemoveChannelMember,
    RenameChannel,
    RenameChannelFingerprint,
    decide_add_member,
    decide_close_channel,
    decide_create_channel,
    decide_remove_member,
    decide_rename_channel,
    project_rename_channel_fingerprint,
)
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    REMOVE_ENDPOINT,
    RegisterEndpoint,
    RemoveEndpoint,
    decide_register_endpoint,
    decide_remove_endpoint,
)
from perdura.kernel.communication.history_import_commands import (
    IMPORT_CHANNEL_HISTORY,
    ImportChannelHistory,
    ImportChannelHistoryFingerprint,
    decide_import_channel_history,
    project_import_channel_history_fingerprint,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
    PostCommunicationMessageFingerprint,
    ResourceAuthorizationValidator,
    decide_post_message,
    project_post_message_fingerprint,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_CREATED,
    CHANNEL_RENAMED,
    ENDPOINT_REGISTERED,
    ENDPOINT_REMOVED,
    MEMBER_ADDED,
    MEMBER_REMOVED,
    MESSAGE_POSTED_SCHEMA_VERSION,
    READ_CURSOR_ADVANCED,
    ChannelClosed,
    ChannelCreated,
    ChannelRenamed,
    EndpointRegistered,
    EndpointRemoved,
    MemberAdded,
    MemberRemoved,
    MessagePosted,
    ReadCursorAdvanced,
)
from perdura.kernel.communication.read_cursor_commands import (
    ADVANCE_READ_CURSOR,
    AdvanceChannelReadCursor,
    AdvanceChannelReadCursorFingerprint,
    decide_advance_channel_read_cursor,
    project_channel_cursor_fingerprint,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    FingerprintProjector,
    default_fingerprint_projector,
)
from perdura.kernel.resource.definitions import ResourceStateSelector
from perdura.kernel.resource.models import ResourceScope
from perdura.kernel.syscall.messages import SYSCALL_REQUESTED
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


class PostSourceValidator(Protocol):
    def __call__(self, command: PostCommunicationMessage, state: BaseModel) -> None: ...


@dataclass(frozen=True)
class CommunicationDecisionDependencies:
    resource_validator: ResourceAuthorizationValidator
    request_sends: Callable[[PostCommunicationMessage, BaseModel], tuple[Message, ...]]
    state_selector: CommunicationStateSelector
    resource_state_selector: ResourceStateSelector
    post_source_validator: PostSourceValidator


class CommunicationStateSelector(Protocol):
    """Select the communication slice from the owning Job state."""

    def __call__(self, state: BaseModel) -> CommunicationState: ...


@dataclass(frozen=True)
class _PostDecision:
    dependencies: CommunicationDecisionDependencies

    def __call__(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        command = _value(data, PostCommunicationMessage)
        self.dependencies.post_source_validator(command, state)
        communication = _state(state, self.dependencies.state_selector)
        resources = self.dependencies.resource_state_selector(
            state, ResourceScope.CONTEXT
        )
        posted = decide_post_message(
            command,
            communication,
            resources=resources,
            resource_validator=self.dependencies.resource_validator,
        )
        return (posted, *self.dependencies.request_sends(command, state))


def communication_message_definitions(
    state_reducer: MessageReducer,
    *,
    scope: MessageScope,
) -> tuple[MessageDefinition, ...]:
    """Return the exact definitions the owning Job registry must install."""

    internal = (
        (ENDPOINT_REGISTERED, EndpointRegistered),
        (ENDPOINT_REMOVED, EndpointRemoved),
        (CHANNEL_CREATED, ChannelCreated),
        (CHANNEL_RENAMED, ChannelRenamed),
        (CHANNEL_CLOSED, ChannelClosed),
        (MEMBER_ADDED, MemberAdded),
        (MEMBER_REMOVED, MemberRemoved),
        (READ_CURSOR_ADVANCED, ReadCursorAdvanced),
    )
    internal_definitions = tuple(
        MessageDefinition(
            name=name,
            scope=scope,
            payload=payload,
            schema_version=SchemaVersion(1),
            reducer=state_reducer,
        )
        for name, payload in internal
    )
    posted = MessageDefinition(
        name=MESSAGE_POSTED,
        scope=scope,
        payload=MessagePosted,
        schema_version=MESSAGE_POSTED_SCHEMA_VERSION,
        reducer=state_reducer,
    )
    return (*internal_definitions[:7], posted, *internal_definitions[7:])


def communication_command_definitions(
    dependencies: CommunicationDecisionDependencies,
) -> tuple[CommandDefinition, ...]:
    """Return exact Job Command definitions without owning a registry."""

    specifications = (
        (
            REGISTER_ENDPOINT,
            RegisterEndpoint,
            _decide_register,
            (ENDPOINT_REGISTERED,),
        ),
        (
            REMOVE_ENDPOINT,
            RemoveEndpoint,
            _decide_remove_endpoint,
            (MEMBER_REMOVED, ENDPOINT_REMOVED),
        ),
        (CREATE_CHANNEL, CreateChannel, _decide_create, (CHANNEL_CREATED,)),
        (RENAME_CHANNEL, RenameChannel, _decide_rename, (CHANNEL_RENAMED,)),
        (
            CLOSE_CHANNEL,
            CloseChannel,
            _decide_close,
            (MEMBER_REMOVED, CHANNEL_CLOSED),
        ),
        (ADD_MEMBER, AddChannelMember, _decide_add, (MEMBER_ADDED,)),
        (
            REMOVE_MEMBER,
            RemoveChannelMember,
            _decide_remove_member,
            (MEMBER_REMOVED,),
        ),
        (
            ADVANCE_READ_CURSOR,
            AdvanceChannelReadCursor,
            _decide_channel_cursor,
            (READ_CURSOR_ADVANCED,),
        ),
    )
    definitions = tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=input_model,
            fingerprint_projector=_fingerprint_projector(input_model),
            authorizer=_Authorizer(dependencies.state_selector),
            decision=partial(
                decision,
                state_selector=dependencies.state_selector,
            ),
            emitted_message_names=emitted,
        )
        for name, input_model, decision, emitted in specifications
    )
    post = CommandDefinition(
        name=POST_MESSAGE,
        actor_scope=ActorScope.CONTEXT,
        input_model=PostCommunicationMessage,
        fingerprint_projector=FingerprintProjector(
            projection_model=PostCommunicationMessageFingerprint,
            covered_input_fields=tuple(PostCommunicationMessage.model_fields),
            project=project_post_message_fingerprint,
        ),
        authorizer=_Authorizer(dependencies.state_selector),
        decision=_PostDecision(dependencies),
        emitted_message_names=(MESSAGE_POSTED, SYSCALL_REQUESTED),
    )
    import_history = CommandDefinition(
        name=IMPORT_CHANNEL_HISTORY,
        actor_scope=ActorScope.CONTEXT,
        input_model=ImportChannelHistory,
        fingerprint_projector=FingerprintProjector(
            projection_model=ImportChannelHistoryFingerprint,
            covered_input_fields=tuple(ImportChannelHistory.model_fields),
            project=project_import_channel_history_fingerprint,
        ),
        authorizer=_Authorizer(dependencies.state_selector),
        decision=partial(
            _decide_import_history,
            state_selector=dependencies.state_selector,
        ),
        emitted_message_names=(ENDPOINT_REGISTERED, MEMBER_ADDED, MESSAGE_POSTED),
    )
    return (
        *definitions[:7],
        post,
        import_history,
        *definitions[7:],
    )


@dataclass(frozen=True)
class _Authorizer:
    state_selector: CommunicationStateSelector

    def __call__(self, data: BaseModel, state: BaseModel) -> bool:
        _state(state, self.state_selector)
        return isinstance(data, BaseModel)


def _decide_register(
    data: BaseModel,
    state: BaseModel,
    *,
    state_selector: CommunicationStateSelector,
) -> tuple[Message, ...]:
    return decide_register_endpoint(
        _value(data, RegisterEndpoint),
        _state(state, state_selector),
    )


def _decide_remove_endpoint(
    data: BaseModel,
    state: BaseModel,
    *,
    state_selector: CommunicationStateSelector,
) -> tuple[Message, ...]:
    return decide_remove_endpoint(
        _value(data, RemoveEndpoint),
        _state(state, state_selector),
    )


def _decide_create(
    data: BaseModel,
    state: BaseModel,
    *,
    state_selector: CommunicationStateSelector,
) -> tuple[Message, ...]:
    return decide_create_channel(
        _value(data, CreateChannel),
        _state(state, state_selector),
    )


def _decide_close(
    data: BaseModel,
    state: BaseModel,
    *,
    state_selector: CommunicationStateSelector,
) -> tuple[Message, ...]:
    return decide_close_channel(
        _value(data, CloseChannel),
        _state(state, state_selector),
    )


def _decide_rename(
    data: BaseModel,
    state: BaseModel,
    *,
    state_selector: CommunicationStateSelector,
) -> tuple[Message, ...]:
    return decide_rename_channel(
        _value(data, RenameChannel),
        _state(state, state_selector),
    )


def _decide_add(
    data: BaseModel,
    state: BaseModel,
    *,
    state_selector: CommunicationStateSelector,
) -> tuple[Message, ...]:
    return decide_add_member(
        _value(data, AddChannelMember),
        _state(state, state_selector),
    )


def _decide_remove_member(
    data: BaseModel,
    state: BaseModel,
    *,
    state_selector: CommunicationStateSelector,
) -> tuple[Message, ...]:
    return decide_remove_member(
        _value(data, RemoveChannelMember),
        _state(state, state_selector),
    )


def _decide_channel_cursor(
    data: BaseModel,
    state: BaseModel,
    *,
    state_selector: CommunicationStateSelector,
) -> tuple[Message, ...]:
    return decide_advance_channel_read_cursor(
        _value(data, AdvanceChannelReadCursor),
        _state(state, state_selector),
    )


def _decide_import_history(
    data: BaseModel,
    state: BaseModel,
    *,
    state_selector: CommunicationStateSelector,
) -> tuple[Message, ...]:
    return decide_import_channel_history(
        _value(data, ImportChannelHistory),
        _state(state, state_selector),
    )


def _state(
    state: BaseModel,
    state_selector: CommunicationStateSelector,
) -> CommunicationState:
    selected = state_selector(state)
    return require_closed_frozen_model_instance(
        selected,
        model_type=CommunicationState,
        location="communication.definitions.state",
    )


def _fingerprint_projector(input_model: type[BaseModel]) -> FingerprintProjector:
    if input_model is RenameChannel:
        return FingerprintProjector(
            projection_model=RenameChannelFingerprint,
            covered_input_fields=tuple(RenameChannel.model_fields),
            project=project_rename_channel_fingerprint,
        )
    if input_model is AdvanceChannelReadCursor:
        return FingerprintProjector(
            projection_model=AdvanceChannelReadCursorFingerprint,
            covered_input_fields=tuple(AdvanceChannelReadCursor.model_fields),
            project=project_channel_cursor_fingerprint,
        )
    return default_fingerprint_projector(input_model)


def _value[ValueT: BaseModel](data: BaseModel, value_type: type[ValueT]) -> ValueT:
    return require_closed_frozen_model_instance(
        data,
        model_type=value_type,
        location=f"communication.definitions.data model={value_type.__qualname__}",
    )


__all__ = [
    "CommunicationDecisionDependencies",
    "CommunicationStateSelector",
    "communication_command_definitions",
    "communication_message_definitions",
]
