"""Instance Actor registrations for private, reference-only IM discovery input."""

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.instance.definition_state import instance_state
from perdura.kernel.instance.im_discovery import (
    CONSUME_IM_DISCOVERY,
    DISCARD_IM_DISCOVERY,
    IM_DISCOVERY_CONSUMED,
    IM_DISCOVERY_DISCARDED,
    IM_DISCOVERY_RESERVED,
    IM_DISCOVERY_RETAINED,
    RESERVE_IM_DISCOVERY,
    RETAIN_IM_DISCOVERY,
    ConsumeIMDiscovery,
    DiscardIMDiscovery,
    IMDiscoveryConsumed,
    IMDiscoveryDiscarded,
    IMDiscoveryReserved,
    IMDiscoveryRetained,
    ReserveIMDiscovery,
    RetainIMDiscovery,
    decide_consume_im_discovery,
    decide_discard_im_discovery,
    decide_reserve_im_discovery,
    decide_retain_im_discovery,
    reduce_im_discovery_message,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    del data
    instance_state(state, location="IM discovery authorization")
    return True


def _command[ModelT: BaseModel](data: BaseModel, model_type: type[ModelT]) -> ModelT:
    return require_closed_frozen_model_instance(
        data,
        model_type=model_type,
        location="IM discovery command",
    )


def _reserve(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    return (
        decide_reserve_im_discovery(
            _command(data, ReserveIMDiscovery),
            instance_state(state, location="IM discovery reservation"),
        ),
    )


def _retain(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    return (
        decide_retain_im_discovery(
            _command(data, RetainIMDiscovery),
            instance_state(state, location="IM discovery publication"),
        ),
    )


def _consume(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    return (
        decide_consume_im_discovery(
            _command(data, ConsumeIMDiscovery),
            instance_state(state, location="IM discovery consumption"),
        ),
    )


def _discard(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    return (
        decide_discard_im_discovery(
            _command(data, DiscardIMDiscovery),
            instance_state(state, location="IM discovery discard"),
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    current = instance_state(state, location="IM discovery reduction")
    return current.model_copy(
        update={"gateways": reduce_im_discovery_message(current.gateways, message)}
    )


def im_discovery_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=RESERVE_IM_DISCOVERY,
            actor_scope=ActorScope.INSTANCE,
            input_model=ReserveIMDiscovery,
            fingerprint_projector=default_fingerprint_projector(ReserveIMDiscovery),
            authorizer=_authorize,
            decision=_reserve,
            emitted_message_names=(IM_DISCOVERY_RESERVED,),
        ),
        CommandDefinition(
            name=RETAIN_IM_DISCOVERY,
            actor_scope=ActorScope.INSTANCE,
            input_model=RetainIMDiscovery,
            fingerprint_projector=default_fingerprint_projector(RetainIMDiscovery),
            authorizer=_authorize,
            decision=_retain,
            emitted_message_names=(IM_DISCOVERY_RETAINED,),
        ),
        CommandDefinition(
            name=CONSUME_IM_DISCOVERY,
            actor_scope=ActorScope.INSTANCE,
            input_model=ConsumeIMDiscovery,
            fingerprint_projector=default_fingerprint_projector(ConsumeIMDiscovery),
            authorizer=_authorize,
            decision=_consume,
            emitted_message_names=(IM_DISCOVERY_CONSUMED,),
        ),
        CommandDefinition(
            name=DISCARD_IM_DISCOVERY,
            actor_scope=ActorScope.INSTANCE,
            input_model=DiscardIMDiscovery,
            fingerprint_projector=default_fingerprint_projector(DiscardIMDiscovery),
            authorizer=_authorize,
            decision=_discard,
            emitted_message_names=(IM_DISCOVERY_DISCARDED,),
        ),
    )


def im_discovery_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=IM_DISCOVERY_RESERVED,
            scope=MessageScope.INSTANCE,
            payload=IMDiscoveryReserved,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
        MessageDefinition(
            name=IM_DISCOVERY_RETAINED,
            scope=MessageScope.INSTANCE,
            payload=IMDiscoveryRetained,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
        MessageDefinition(
            name=IM_DISCOVERY_CONSUMED,
            scope=MessageScope.INSTANCE,
            payload=IMDiscoveryConsumed,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
        MessageDefinition(
            name=IM_DISCOVERY_DISCARDED,
            scope=MessageScope.INSTANCE,
            payload=IMDiscoveryDiscarded,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )
