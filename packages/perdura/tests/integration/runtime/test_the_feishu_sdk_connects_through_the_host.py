"""The unchanged Feishu SDK connects with an address and a bot the Host read.

Feishu answers at its own address on this machine; the websocket it names is a
loopback server. Loading the SDK takes seconds, which the Host does in a thread.
"""

from __future__ import annotations

from pathlib import Path
from threading import get_ident
from types import ModuleType

import anyio
import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.plugin_dependency_install import seed_v014_feishu_store
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_vendors import (
    ScriptedVendors,
    VendorReply,
    VendorRequest,
    json_reply,
)
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from websockets.asyncio.server import ServerConnection, serve

pytestmark = pytest.mark.anyio

_BOT = {"open_id": "ou_bot", "app_name": "Local Bot"}


@pytest.mark.parametrize("named_at", ["bot", "application"])
async def test_an_account_connects_and_knows_its_bot(
    named_at: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    seed_v014_feishu_store(store)
    connected = anyio.Event()
    load_module = PLUGIN_MODULE_LOADER.load_module
    loaded_on: list[int] = []

    def load(package: PluginModulePackage, module: str) -> ModuleType:
        if module == "live_adapter":
            loaded_on.append(get_ident())
        return load_module(package, module)

    monkeypatch.setattr(PLUGIN_MODULE_LOADER, "load_module", load)

    async def hold(connection: ServerConnection) -> None:
        connected.set()
        await connection.wait_closed()

    async with serve(hold, "127.0.0.1", 0) as sockets:
        port = next(iter(sockets.sockets)).getsockname()[1]

        def feishu(request: VendorRequest) -> VendorReply:
            if request.path.endswith("/tenant_access_token/internal"):
                return json_reply(
                    {"code": 0, "tenant_access_token": "dummy", "expire": 7200}
                )
            if request.path == "/callback/ws/endpoint":
                url = f"ws://127.0.0.1:{port}/?device_id=d&service_id=1"
                return json_reply({"code": 0, "data": {"URL": url}})
            assert request.headers["authorization"] == "Bearer dummy"
            if request.path == "/open-apis/bot/v3/info":
                return json_reply({"code": 0, "bot": _BOT if named_at == "bot" else {}})
            app = {"app_name": "Local Bot", "bot_info": {"open_id": "ou_bot"}}
            return json_reply({"code": 0, "data": {"app": app}})

        with ScriptedVendors(
            tmp_path / "vendors", {"open.feishu.cn": feishu}
        ) as vendors:
            vendors.route(monkeypatch)
            monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(vendors.ca_path))
            async with open_lane_host(store) as host:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await connected.wait()
                    # Feishu sees the connection before the Host lists it.
                    while not (
                        listed := (
                            await host.http.get("/ui-api/v1/plugins/im/presence")
                        ).json()
                    ):
                        await anyio.sleep(0.02)
                [account] = listed
                assert account["bot_name"] == "Local Bot"
    assert loaded_on[0] != get_ident()
