"""The Host egress seam a plugin reaches an operator-configured endpoint through.

A plugin that speaks to a destination an operator closed in configuration never
constructs the owner of that destination: it asks the Host for one. This module
declares that ask — the factory, the port it yields, the refusal both sides
name, and the one derivation from an HTTP URL to the endpoint it will connect
to. The owner itself is a live transport and belongs to the runtime, which no
plugin imports.
"""

from __future__ import annotations

import urllib.parse
from enum import StrEnum, unique
from typing import Literal, Protocol

from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkEgressPort,
)
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from pydantic import BaseModel, ConfigDict


@unique
class NetworkEgressEventKind(StrEnum):
    DENIED = "denied"


class NetworkEgressDenialEvent(BaseModel):
    """The gateway's exact structured denial event, including structural None."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    event: Literal[NetworkEgressEventKind.DENIED] = NetworkEgressEventKind.DENIED
    endpoint: str
    refusal: PermissionRefusal | None


class NetworkEgressDenied(PermissionError):
    """Carry the egress owner's canonical refusal without deciding authority.

    Structural failures with no canonical target retain ``refusal=None``.
    Task permission decisions always carry the actual resolver's refusal.
    """

    def __init__(
        self,
        message: str,
        *,
        refusal: PermissionRefusal | None = None,
        destination: NetworkDestinationRequirement | None = None,
    ) -> None:
        super().__init__(message)
        self.refusal = refusal
        self.destination = destination

    @property
    def agent_sentence(self) -> str:
        return (
            "" if self.refusal is None else self.refusal.to_exception().agent_sentence
        )


def http_destination(url: str) -> NetworkDestinationRequirement:
    """Derive the concrete endpoint one HTTP URL will connect to.

    Every live upstream connection has a concrete port, so the scheme default
    is resolved here rather than left as an all-ports authority. The sole
    authority for that derivation: both egress owners and every plugin that
    names an endpoint by its URL read this instead of parsing a URL themselves.
    """

    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise NetworkEgressDenied(
            "host_egress.py:http_destination: only HTTP(S) URLs with a "
            f"hostname are supported; url={url!r}"
        )
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as error:
        raise NetworkEgressDenied(
            "host_egress.py:http_destination: URL contains an invalid port; "
            f"url={url!r}"
        ) from error
    return NetworkDestinationRequirement(
        host=parsed.hostname,
        port=port,
    )


class HostConfiguredEgressPort(NetworkEgressPort, Protocol):
    """One egress owner closed over the single endpoint it may reach.

    ``endpoint`` is that endpoint, exactly as configuration wrote it. A caller
    that has to name the destination it is already connected to — a mail client
    handshaking against the configured host, a media path deciding whether a
    runtime URL is still the configured one — reads it here instead of keeping
    a second copy of what it asked for.
    """

    @property
    def endpoint(self) -> NetworkDestinationRequirement: ...


class HostConfiguredEgressFactory(Protocol):
    """Yield the owner of one endpoint an operator closed in configuration.

    This is how a plugin obtains egress: the Host binds one implementation at
    the composition root and hands it down the same channel a plugin's
    configuration already arrives on. A plugin therefore depends on this
    contract and never on a transport, and it cannot widen what it was given —
    each call yields an owner for exactly the endpoint it named.
    """

    def __call__(
        self,
        endpoint: NetworkDestinationRequirement,
    ) -> HostConfiguredEgressPort: ...


__all__ = [
    "HostConfiguredEgressFactory",
    "HostConfiguredEgressPort",
    "NetworkEgressDenialEvent",
    "NetworkEgressDenied",
    "http_destination",
]
