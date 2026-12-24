"""Dashboard viewed-record command and Message definitions."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.instance.dashboard_seen import (
    DASHBOARD_SEEN_RECORDED,
    RECORD_DASHBOARD_SEEN,
    DashboardSeenRecorded,
    RecordDashboardSeen,
    decide_dashboard_seen,
)
from perdura.kernel.instance.definition_state import (
    instance_state,
    refuse_instance_object_fact_reducer,
)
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
            reducer=refuse_instance_object_fact_reducer,
        ),
    )


__all__ = ["dashboard_seen_command_definitions", "dashboard_seen_message_definitions"]
