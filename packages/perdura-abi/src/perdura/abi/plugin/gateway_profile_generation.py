"""Cross-boundary Gateway Profile generation values."""

from __future__ import annotations

from enum import StrEnum
from typing import NewType

from perdura.abi.plugin.gateway import GatewayProfileId
from pydantic import BaseModel, ConfigDict

RuntimeGenerationId = NewType("RuntimeGenerationId", str)


class GatewayProfileRuntimeStatus(StrEnum):
    STARTING = "starting"
    READY = "ready"
    FAILED = "failed"
    STOPPING = "stopping"
    CLOSED = "closed"


class GatewayProfileFailureStage(StrEnum):
    CONNECT = "connect"
    CONSUME = "consume"
    INGRESS = "ingress"
    DISCONNECT = "disconnect"


class GatewayProfileFailureKind(StrEnum):
    OTHER = "other"
    MISSING_DEPENDENCY = "missing_dependency"


class GatewayProfileRuntimeFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: GatewayProfileId
    platform: str
    connection_name: str
    generation_id: RuntimeGenerationId
    stage: GatewayProfileFailureStage
    kind: GatewayProfileFailureKind = GatewayProfileFailureKind.OTHER
    error_type: str
    error_message: str


class GatewayProfileRuntimeReady(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: GatewayProfileId
    platform: str
    connection_name: str
    generation_id: RuntimeGenerationId


class GatewayProfileRuntimeStopped(BaseModel):
    """One generation of a Profile's transport reached its ordinary end.

    Failure and readiness are not the only ways a live transport ends: an
    operator disconnect and an instance shutdown both close it deliberately.
    Naming that ending is what keeps a readiness fact from outliving the
    transport it describes.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: GatewayProfileId
    platform: str
    connection_name: str
    generation_id: RuntimeGenerationId


__all__ = [
    "GatewayProfileFailureKind",
    "GatewayProfileFailureStage",
    "GatewayProfileRuntimeFailure",
    "GatewayProfileRuntimeReady",
    "GatewayProfileRuntimeStatus",
    "GatewayProfileRuntimeStopped",
    "RuntimeGenerationId",
]
