"""Concrete Backend server-state adapters for remote-access capabilities."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.app.backend_dashboard import (
    BackendPairingPort,
    BackendRemoteListener,
    BackendRemoteLogin,
)
from perdura.infra.transport.remote_access.login import RemoteLoginState
from perdura.infra.transport.remote_access.tailscale_funnel import TailscaleFunnelState


class LocalOnlyRemoteListener:
    def state(self) -> TailscaleFunnelState:
        return TailscaleFunnelState(
            enabled=False,
            remote_url=None,
        )

    async def refresh(self) -> TailscaleFunnelState:
        return self.state()

    def want_open(self) -> None:
        raise ValueError("LocalOnlyRemoteListener: remote access is unavailable")

    async def enable(self) -> TailscaleFunnelState:
        raise ValueError("LocalOnlyRemoteListener.enable: remote access is unavailable")

    async def disable(self) -> TailscaleFunnelState:
        return self.state()


class LocalOnlyRemoteLogin:
    def state(self) -> RemoteLoginState:
        return RemoteLoginState()

    async def refresh(self) -> RemoteLoginState:
        return self.state()

    async def start_login(self, *, open_on_ready: bool = False) -> object:
        raise ValueError("LocalOnlyRemoteLogin.start_login: login is unavailable")

    async def withdraw_open_wish(self) -> None:
        return None


@dataclass(frozen=True)
class RemoteAccessBackendServerState:
    remote_listener: BackendRemoteListener
    remote_login: BackendRemoteLogin
    pairing: BackendPairingPort | None = None


def build_local_only_backend_server_state() -> RemoteAccessBackendServerState:
    return RemoteAccessBackendServerState(
        remote_listener=LocalOnlyRemoteListener(),
        remote_login=LocalOnlyRemoteLogin(),
    )


__all__ = [
    "RemoteAccessBackendServerState",
    "build_local_only_backend_server_state",
]
