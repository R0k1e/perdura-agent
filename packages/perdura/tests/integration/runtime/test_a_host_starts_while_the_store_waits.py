"""A keychain that waits for a person keeps only its own accounts from connecting.

A saved account needs its credential when the Host starts. The Host starts, its
pages open and another Agent is created while the store waits, and the account
connects once the value is given.
"""

from pathlib import Path

import anyio
import pytest
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import SCRIPTED_MODEL_ID, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from helpers.waiting_secret_store import WaitingReads
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.anyio

_CREDENTIAL = "waiting-account-credential"


async def test_a_host_starts_while_an_account_waits_for_its_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = ScriptedFeishuTransport(monkeypatch)
    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            catalog = await host.http.get("/ui-api/v1/plugins/catalog")
            version = next(
                item["latest_version"]
                for item in catalog.json()["packages"]
                if item["name"] == "feishu"
            )
            written = await host.http.post(
                f"/ui-api/v1/plugins/feishu/{version}/config",
                json={
                    "values": {
                        "profiles": [
                            {
                                "name": "main",
                                "enabled": True,
                                "fields": {
                                    "app_id": transport.app_id,
                                    "app_secret": _CREDENTIAL,
                                },
                                "account_identity": {
                                    "principal": transport.app_id,
                                    "service": "https://open.feishu.cn",
                                },
                            }
                        ]
                    }
                },
                headers=headers("configure", "configure"),
            )
            assert written.status_code == 200, written.text
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not transport.connections:
                    await anyio.sleep(0.05)
            transport.close()

        transport.connections.clear()
        store = WaitingReads(monkeypatch, _CREDENTIAL)
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                async with open_lane_host(tmp_path) as host:
                    assert store.asked.is_set()
                    page = await host.http.get("/ui-api/v1/settings/instance")
                    assert page.status_code == 200, page.text
                    created = await host.sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Stay quiet",
                            spec=ContextCreateSpec(
                                model_id=SCRIPTED_MODEL_ID, mcp_servers=()
                            ),
                        ),
                        idempotency_key=IdempotencyKey("other"),
                    )
                    assert isinstance(created, Success), created
                    assert transport.connections == []
                    store.released.set()
                    while not transport.connections:
                        await anyio.sleep(0.05)
                    transport.close()
        finally:
            store.released.set()
        assert store.on_loop == 0
