from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import pytest
from helpers.gateway_identity import NoGatewaySpecReads
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMSetupSessionState,
    IMSetupSessionStatus,
)
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort


@dataclass
class _Setup:
    """The setup coordinator the port delegates every session call to."""

    status: IMSetupSessionStatus
    watched: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    read: list[str] = field(default_factory=list)

    def get_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        self.read.append(session_id)
        return self.status

    def cancel_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        self.cancelled.append(session_id)
        return self.status

    def watch_gateway_session(
        self, session_id: str
    ) -> AsyncIterator[IMSetupSessionStatus]:
        self.watched.append(session_id)
        return self._rounds()

    async def _rounds(self) -> AsyncIterator[IMSetupSessionStatus]:
        yield self.status


@dataclass
class _Transport:
    connected: list[GatewayProfile] = field(default_factory=list)

    async def connect(self, profile: GatewayProfile) -> None:
        self.connected.append(profile)

    async def disconnect(self, *, platform: str, name: str) -> dict[str, object]:
        return {"platform": platform, "name": name}


def _status(state: IMSetupSessionState) -> IMSetupSessionStatus:
    return IMSetupSessionStatus(
        session_id="setup-1",
        platform="telegram",
        name="main",
        state=state,
    )


def _port(
    setup: _Setup, transport: _Transport | None = None
) -> CoordinatedIMOperationPort:
    return CoordinatedIMOperationPort(
        gateway_specs=NoGatewaySpecReads(),
        setup=setup,
        transport=transport or _Transport(),
    )


@pytest.mark.anyio
async def test_watching_a_session_yields_the_coordinator_rounds() -> None:
    setup = _Setup(_status(IMSetupSessionState.WAITING_FOR_SCAN))

    rounds = [round_ async for round_ in _port(setup).watch_setup_session("setup-1")]

    assert rounds == [setup.status]
    assert setup.watched == ["setup-1"]


def test_cancelling_and_reading_a_session_delegate_to_the_coordinator() -> None:
    setup = _Setup(_status(IMSetupSessionState.CANCELLED))
    port = _port(setup)

    assert port.cancel_setup_session("setup-1") == setup.status
    assert port.get_setup_session("setup-1") == setup.status
    assert setup.cancelled == ["setup-1"]
    assert setup.read == ["setup-1"]
