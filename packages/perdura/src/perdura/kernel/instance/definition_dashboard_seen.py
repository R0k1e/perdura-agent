"""Dashboard viewed-record command and Message definitions."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.dashboard_seen import (
    DASHBOARD_SEEN_RECORDED,
    RECORD_DASHBOARD_SEEN,
    DashboardSeenRecorded,
    RecordDashboardSeen,
    decide_dashboard_seen,
    reduce_dashboard_seen,
)
from perdura.kernel.instance.definition_state import instance_state
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


def _command(data: BaseModel) -> RecordDashboardSeen:
    return require_closed_frozen_model_instance(
        data,
        model_type=RecordDashboardSeen,
        location="instance definitions RecordDashboardSeen",
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    _command(data)
    instance_state(state, location="dashboard seen authorizer state")
    return True


def _decide(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    instance_state(state, location="dashboard seen decision state")
    return (decide_dashboard_seen(_command(data)),)


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    validated = instance_state(state, location="dashboard seen reducer state")
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=DashboardSeenRecorded,
        location="dashboard seen reducer Message.data",
    )
    return _with_seen(validated, payload)


def _with_seen(state: InstanceState, payload: DashboardSeenRecorded) -> InstanceState:
    return state.model_copy(
        update={"dashboard_seen": reduce_dashboard_seen(state.dashboard_seen, payload)}
    )


def dashboard_seen_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=RECORD_DASHBOARD_SEEN,
            actor_scope=ActorScope.INSTANCE,
            input_model=RecordDashboardSeen,
            fingerprint_projector=default_fingerprint_projector(RecordDashboardSeen),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(DASHBOARD_SEEN_RECORDED,),
        ),
    )


def dashboard_seen_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=DASHBOARD_SEEN_RECORDED,
            scope=MessageScope.INSTANCE,
            payload=DashboardSeenRecorded,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )


__all__ = ["dashboard_seen_command_definitions", "dashboard_seen_message_definitions"]
