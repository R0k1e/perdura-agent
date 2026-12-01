"""Gateway Profile generation contracts."""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
    GatewayProfileRuntimeStopped,
)
from perdura.primitive.identities import CommandName, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict

MARK_GATEWAY_PROFILE_RUNTIME_FAILED = CommandName("gateway.mark_profile_runtime_failed")
MARK_GATEWAY_PROFILE_RUNTIME_READY = CommandName("gateway.mark_profile_runtime_ready")
MARK_GATEWAY_PROFILE_RUNTIME_STOPPED = CommandName(
    "gateway.mark_profile_runtime_stopped"
)
GATEWAY_PROFILE_RUNTIME_FAILED = parse_message_name("runtime.gateway_connection.failed")
GATEWAY_PROFILE_RUNTIME_READY = parse_message_name("runtime.gateway_connection.ready")
GATEWAY_PROFILE_RUNTIME_STOPPED = parse_message_name(
    "runtime.gateway_connection.stopped"
)


class MarkGatewayProfileRuntimeFailed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    failure: GatewayProfileRuntimeFailure
    message_id: MessageId
    occurred_at: OccurredAt


class MarkGatewayProfileRuntimeReady(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    runtime: GatewayProfileRuntimeReady
    message_id: MessageId
    occurred_at: OccurredAt


class GatewayProfileRuntimeFailed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    failure: GatewayProfileRuntimeFailure


class GatewayProfileRuntimeReadyRecorded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    runtime: GatewayProfileRuntimeReady


class MarkGatewayProfileRuntimeStopped(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    stopped: GatewayProfileRuntimeStopped
    message_id: MessageId
    occurred_at: OccurredAt


class GatewayProfileRuntimeStoppedRecorded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    stopped: GatewayProfileRuntimeStopped


__all__ = [
    "GATEWAY_PROFILE_RUNTIME_FAILED",
    "GATEWAY_PROFILE_RUNTIME_READY",
    "GATEWAY_PROFILE_RUNTIME_STOPPED",
    "MARK_GATEWAY_PROFILE_RUNTIME_FAILED",
    "MARK_GATEWAY_PROFILE_RUNTIME_READY",
    "MARK_GATEWAY_PROFILE_RUNTIME_STOPPED",
    "GatewayProfileRuntimeFailed",
    "GatewayProfileRuntimeReadyRecorded",
    "GatewayProfileRuntimeStoppedRecorded",
    "MarkGatewayProfileRuntimeFailed",
    "MarkGatewayProfileRuntimeReady",
    "MarkGatewayProfileRuntimeStopped",
]
