"""Initial Feishu acquisition crosses the real SDK and a local websocket server."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.scripted_vendors import (
    ScriptedVendors,
    VendorReply,
    VendorRequest,
    json_reply,
)
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    IMAdapter,
)
from perdura.abi.plugin.gateway_profile_generation import GatewayProfileRuntimeStatus
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.infra.runtime.gateway.im_adapter_coordinator import IMAdapterRuntime
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu import adapter as feishu
from websockets.asyncio.server import ServerConnection, serve


@asynccontextmanager
async def local_socket() -> AsyncIterator[str]:
    async def receive(connection: ServerConnection) -> None:
        await connection.wait_closed()

    async with serve(receive, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}/socket?device_id=test&service_id=1"


@pytest.mark.anyio
@pytest.mark.parametrize("status", (503, 429, 401))
@pytest.mark.parametrize("recovers", (True, False))
async def test_feishu_sdk_initial_provider_failure_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: int,
    recovers: bool,
) -> None:
    attempts = 0

    async def identity(config):
        return None

    class Builder:
        def build(self, profile: GatewayProfile) -> IMAdapter:
            return feishu.FeiShuAdapter(
                egress=host_configured_egress,
                app_id="test-app",
                app_secret="test-secret",  # pragma: allowlist secret
                connection_name="initial-retry",
            )

    class Ingress:
        async def ingest_provider_event(self, profile, event):
            return None

    profile = GatewayProfile(
        profile_id=GatewayProfileId("feishu:initial-retry"),
        owner=IMProfileOwner.instance(),
        platform="feishu",
        connection_name="initial-retry",
    )
    async with local_socket() as url:

        def endpoint(request: VendorRequest) -> VendorReply:
            nonlocal attempts
            assert request.path == "/callback/ws/endpoint"
            attempts += 1
            if recovers and attempts > 1:
                return json_reply({"code": 0, "data": {"URL": url}})
            return json_reply({"msg": "provider refused connection"}, status)

        monkeypatch.setattr(feishu, "fetch_bot_identity", identity)
        vendors = ScriptedVendors(tmp_path, {"open.feishu.cn": endpoint})
        vendors.route(monkeypatch)
        with vendors:
            async with IMAdapterRuntime(
                builder=Builder(), ingress=Ingress()
            ) as runtime:
                if recovers and status != 401:
                    await runtime.connect(profile)
                    assert (
                        runtime.profile_status(profile.profile_id)
                        is GatewayProfileRuntimeStatus.READY
                    )
                    assert attempts == 2
                else:
                    with pytest.raises(feishu.FeiShuWebSocketStartupFailure):
                        await runtime.connect(profile)
                    assert (
                        runtime.profile_status(profile.profile_id)
                        is GatewayProfileRuntimeStatus.FAILED
                    )
                    assert attempts == (1 if status == 401 else 4)
