"""Gateway Profile generation Message and Command definitions."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageScope,
)
from perdura.kernel.instance.definition_state import (
    instance_state,
    refuse_instance_object_fact_reducer,
)
from perdura.kernel.instance.gateway_profile_generations import (
    GATEWAY_PROFILE_RUNTIME_FAILED,
    GATEWAY_PROFILE_RUNTIME_READY,
    GATEWAY_PROFILE_RUNTIME_STOPPED,
    MARK_GATEWAY_PROFILE_RUNTIME_FAILED,
    MARK_GATEWAY_PROFILE_RUNTIME_READY,
    MARK_GATEWAY_PROFILE_RUNTIME_STOPPED,
    GatewayProfileRuntimeFailed,
    GatewayProfileRuntimeReadyRecorded,
    GatewayProfileRuntimeStoppedRecorded,
    MarkGatewayProfileRuntimeFailed,
    MarkGatewayProfileRuntimeReady,
    MarkGatewayProfileRuntimeStopped,
)
from perdura.kernel.instance.gateways import (
    decide_mark_gateway_profile_runtime_failed,
    decide_mark_gateway_profile_runtime_ready,
    decide_mark_gateway_profile_runtime_stopped,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


def _gateway_runtime_command[ModelT: BaseModel](
    data: BaseModel,
    model_type: type[ModelT],
) -> ModelT:
    return require_closed_frozen_model_instance(
        data,
        model_type=model_type,
        location=f"instance definitions {model_type.__name__}",
    )


def _authorize_failed(data: BaseModel, state: BaseModel) -> bool:
    command = _gateway_runtime_command(data, MarkGatewayProfileRuntimeFailed)
    gateways = instance_state(
        state, location="gateway profile runtime failure authorizer state"
    ).gateways
    existing = gateways.runtime_failure(command.failure.profile_id)
    return existing is None or existing.generation_id != command.failure.generation_id


def _authorize_ready(data: BaseModel, state: BaseModel) -> bool:
    command = _gateway_runtime_command(data, MarkGatewayProfileRuntimeReady)
    gateways = instance_state(
        state, location="gateway profile runtime ready authorizer state"
    ).gateways
    existing = gateways.ready_runtime(command.runtime.profile_id)
    return existing is None or existing.generation_id != command.runtime.generation_id


def _authorize_stopped(data: BaseModel, state: BaseModel) -> bool:
    """Only the generation that currently holds readiness may end it.

    A late stop from a superseded generation must not retract the readiness a
    newer generation established, and a profile that holds no readiness has
    nothing to stop.
    """

    command = _gateway_runtime_command(data, MarkGatewayProfileRuntimeStopped)
    gateways = instance_state(
        state, location="gateway profile runtime stop authorizer state"
    ).gateways
    existing = gateways.ready_runtime(command.stopped.profile_id)
    return existing is not None and existing.generation_id == (
        command.stopped.generation_id
    )


def _decide_failed(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _gateway_runtime_command(data, MarkGatewayProfileRuntimeFailed)
    gateways = instance_state(
        state, location="gateway profile runtime failure decision state"
    ).gateways
    return (decide_mark_gateway_profile_runtime_failed(command, gateways),)


def _decide_ready(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _gateway_runtime_command(data, MarkGatewayProfileRuntimeReady)
    gateways = instance_state(
        state, location="gateway profile runtime ready decision state"
    ).gateways
    return (decide_mark_gateway_profile_runtime_ready(command, gateways),)


def _decide_stopped(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _gateway_runtime_command(data, MarkGatewayProfileRuntimeStopped)
    gateways = instance_state(
        state, location="gateway profile runtime stop decision state"
    ).gateways
    return (decide_mark_gateway_profile_runtime_stopped(command, gateways),)


def gateway_runtime_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=MARK_GATEWAY_PROFILE_RUNTIME_FAILED,
            actor_scope=ActorScope.INSTANCE,
            input_model=MarkGatewayProfileRuntimeFailed,
            fingerprint_projector=default_fingerprint_projector(
                MarkGatewayProfileRuntimeFailed
            ),
            authorizer=_authorize_failed,
            decision=_decide_failed,
            emitted_message_names=(GATEWAY_PROFILE_RUNTIME_FAILED,),
        ),
        CommandDefinition(
            name=MARK_GATEWAY_PROFILE_RUNTIME_READY,
            actor_scope=ActorScope.INSTANCE,
            input_model=MarkGatewayProfileRuntimeReady,
            fingerprint_projector=default_fingerprint_projector(
                MarkGatewayProfileRuntimeReady
            ),
            authorizer=_authorize_ready,
            decision=_decide_ready,
            emitted_message_names=(GATEWAY_PROFILE_RUNTIME_READY,),
        ),
        CommandDefinition(
            name=MARK_GATEWAY_PROFILE_RUNTIME_STOPPED,
            actor_scope=ActorScope.INSTANCE,
            input_model=MarkGatewayProfileRuntimeStopped,
            fingerprint_projector=default_fingerprint_projector(
                MarkGatewayProfileRuntimeStopped
            ),
            authorizer=_authorize_stopped,
            decision=_decide_stopped,
            emitted_message_names=(GATEWAY_PROFILE_RUNTIME_STOPPED,),
        ),
    )


def gateway_runtime_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=GATEWAY_PROFILE_RUNTIME_FAILED,
            scope=MessageScope.INSTANCE,
            payload=GatewayProfileRuntimeFailed,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        ),
        MessageDefinition(
            name=GATEWAY_PROFILE_RUNTIME_READY,
            scope=MessageScope.INSTANCE,
            payload=GatewayProfileRuntimeReadyRecorded,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        ),
        MessageDefinition(
            name=GATEWAY_PROFILE_RUNTIME_STOPPED,
            scope=MessageScope.INSTANCE,
            payload=GatewayProfileRuntimeStoppedRecorded,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        ),
    )


__all__ = [
    "gateway_runtime_command_definitions",
    "gateway_runtime_message_definitions",
]
