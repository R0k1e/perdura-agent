"""Typed remote-server and client-transport failures returned by the SDK."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal

from perdura.sdk._generated.models import (
    RemoteProblem,
    RemoteProblemEnvelope,
    RemoteProblemKind,
)
from pydantic import BaseModel, ConfigDict, Field


@unique
class TransportFailureKind(StrEnum):
    INVALID_OPTIONS = "invalid_options"
    CLIENT_CLOSED = "client_closed"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    PROTOCOL = "protocol"


class InvalidOptionsTransportFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[TransportFailureKind.INVALID_OPTIONS] = (
        TransportFailureKind.INVALID_OPTIONS
    )
    message: str
    request_id: str


class ClientClosedTransportFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[TransportFailureKind.CLIENT_CLOSED] = (
        TransportFailureKind.CLIENT_CLOSED
    )
    message: str = "The SDK client is closed."
    request_id: str


class TimeoutTransportFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[TransportFailureKind.TIMEOUT] = TransportFailureKind.TIMEOUT
    message: str = "The remote application request timed out."
    request_id: str


class UnavailableTransportFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[TransportFailureKind.UNAVAILABLE] = TransportFailureKind.UNAVAILABLE
    message: str = "The remote application service is unavailable."
    request_id: str


class ProtocolTransportFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[TransportFailureKind.PROTOCOL] = TransportFailureKind.PROTOCOL
    message: str = "The remote application returned an invalid protocol response."
    request_id: str
    status_code: int | None = None


TransportFailure = Annotated[
    InvalidOptionsTransportFailure
    | ClientClosedTransportFailure
    | TimeoutTransportFailure
    | UnavailableTransportFailure
    | ProtocolTransportFailure,
    Field(discriminator="kind"),
]

RemoteFailure = RemoteProblem | TransportFailure


__all__ = [
    "ClientClosedTransportFailure",
    "InvalidOptionsTransportFailure",
    "ProtocolTransportFailure",
    "RemoteFailure",
    "RemoteProblem",
    "RemoteProblemEnvelope",
    "RemoteProblemKind",
    "TimeoutTransportFailure",
    "TransportFailure",
    "TransportFailureKind",
    "UnavailableTransportFailure",
]
