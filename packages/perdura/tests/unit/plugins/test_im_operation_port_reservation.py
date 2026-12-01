from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.gateway_identity import NoGatewaySpecReads
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort
from perdura.primitive.identities import OperationId


@dataclass
class _Setup:
    status: IMSetupSessionStatus
    reserved: list[tuple[IMSetupSessionStartRequest, Path | None]] = field(
        default_factory=list
    )
    started: list[tuple[str, OperationId]] = field(default_factory=list)
    refresh_reserved: list[tuple[str, IMProfileOwner, Path | None]] = field(
        default_factory=list
    )
    refresh_started: list[tuple[str, OperationId]] = field(default_factory=list)

    async def reserve_setup_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        self.reserved.append((request, owner_private_root))
        return self.status

    async def start_setup_session(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
    ) -> IMSetupSessionStatus:
        self.started.append((session_id, lifecycle_operation_id))
        return self.status

    async def reserve_setup_refresh(
        self,
        session_id: str,
        owner: IMProfileOwner,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        self.refresh_reserved.append((session_id, owner, owner_private_root))
        return self.status

    async def start_setup_refresh(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
    ) -> IMSetupSessionStatus:
        self.refresh_started.append((session_id, lifecycle_operation_id))
        return self.status


class _Transport:
    def require_interaction_supported(self, **_: object) -> None:
        raise NotImplementedError

    async def connect(self, profile: GatewayProfile) -> None:
        raise NotImplementedError

    async def disconnect(self, *, platform: str, name: str) -> dict[str, object]:
        return {"platform": platform, "name": name}


def _status() -> IMSetupSessionStatus:
    return IMSetupSessionStatus(
        session_id="test_im:main:session",
        platform="test_im",
        name="main",
        state=IMSetupSessionState.STARTING,
    )


def _request() -> IMSetupSessionStartRequest:
    return IMSetupSessionStartRequest(
        platform="test_im",
        owner=IMProfileOwner.instance(),
    )


@pytest.mark.anyio
async def test_port_reserves_before_explicit_lifecycle_start() -> None:
    setup = _Setup(_status())
    port = CoordinatedIMOperationPort(
        gateway_specs=NoGatewaySpecReads(), setup=setup, transport=_Transport()
    )
    request = _request()
    lifecycle_operation_id = OperationId("im-setup-lifecycle-1")

    reserved = await port.reserve_setup_session(
        request,
        owner_private_root="/tmp/private",
    )
    started = await port.start_setup_session(
        reserved.session_id,
        lifecycle_operation_id,
        owner_private_root="/tmp/private",
    )

    assert reserved == started == setup.status
    assert setup.reserved == [(request, Path("/tmp/private"))]
    assert setup.started == [(setup.status.session_id, lifecycle_operation_id)]


@pytest.mark.anyio
async def test_refresh_reservation_and_start_keep_the_new_lifecycle_identity() -> None:
    setup = _Setup(_status())
    port = CoordinatedIMOperationPort(
        gateway_specs=NoGatewaySpecReads(), setup=setup, transport=_Transport()
    )
    lifecycle_operation_id = OperationId("im-setup-refresh-lifecycle-2")

    reserved = await port.reserve_setup_refresh(
        setup.status.session_id,
        IMProfileOwner.context("context-1"),
        owner_private_root="/tmp/private",
    )
    started = await port.start_setup_refresh(
        reserved.session_id,
        lifecycle_operation_id,
        owner_private_root="/tmp/private",
    )

    assert reserved == started == setup.status
    assert setup.refresh_reserved == [
        (
            setup.status.session_id,
            IMProfileOwner.context("context-1"),
            Path("/tmp/private"),
        )
    ]
    assert setup.refresh_started == [(setup.status.session_id, lifecycle_operation_id)]
