"""An account whose connection is refused does not stop the Agent's other work."""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.scripted_feishu_transport import ScriptedFeishuTransport

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.gateway")]


async def _configure(host: LaneHost, name: str, secret: str) -> None:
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
                            "app_id": ScriptedFeishuTransport.app_id,
                            "app_secret": secret,
                        },
                        "account_identity": {
                            "principal": ScriptedFeishuTransport.app_id,
                            "service": "https://open.feishu.cn",
                        },
                    }
                ]
            }
        },
        headers=headers(name, name),
    )
    assert written.status_code == 200, written.text


async def test_an_account_that_cannot_connect_leaves_its_context_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = ScriptedFeishuTransport(monkeypatch)
    transport.refusals[ScriptedFeishuTransport.app_id] = PermissionError(
        "the application was revoked"
    )
    reply = execute_python_turn("Take the message.", return_expression())
    async with (
        scripted_inference(tmp_path, monkeypatch, (reply,) * 4),
        open_lane_host(tmp_path) as host,
    ):
        try:
            await _configure(host, "configure", "synthetic-secret-one")
            personal = await permitted_personal_context(host)
            await converse(host, personal, "Hello.")
            await converse(host, personal, "Hello again.")

            attempts_before_reconfiguration = len(transport.connections)
            assert attempts_before_reconfiguration >= 1
            gateways = host_server_state(host.app).services.runtime.state.gateways
            (profile,) = gateways.profiles
            failure = gateways.runtime_failure(profile.profile_id)
            assert failure is not None
            assert "the application was revoked" in failure.error_message

            del transport.refusals[ScriptedFeishuTransport.app_id]
            await _configure(host, "configure-again", "synthetic-secret-two")
            await converse(host, personal, "And now?")
            assert len(transport.connections) > attempts_before_reconfiguration
            gateways = host_server_state(host.app).services.runtime.state.gateways
            assert gateways.runtime_failure(profile.profile_id) is None
        finally:
            transport.close()
