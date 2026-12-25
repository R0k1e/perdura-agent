"""A Plugin that lacks required configuration is refused with a way out that works."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import allow_instance_leavings
from perdura.abi.plugin.permission import PluginBindingPermissionObject
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]

_NAME, _VERSION, _FIELD = "needs-a-key", "0.1.0", "vendor_api_key"


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The Agent turns use the prepared sandbox to scaffold a dependency-free draft and to admit and enable its canonical bytes; no turn runs a package manager.",
)
def _install():
    return execute_python_turn(
        "Install a Plugin that declares a required field.",
        f"""import json
# A secret of this workspace alone does not configure the Plugin.
await workspace.secrets.store({_FIELD!r}, "workspace-value")
draft = await workspace.plugins.dev.new({_NAME!r}, {_VERSION!r})
manifest = me.workspace / draft["path"] / "plugin.json"
content = json.loads(manifest.read_text())
content["extensions"]["dev.perdura"]["config"] = {{"required": [{{"name": {_FIELD!r}}}]}}
manifest.write_text(json.dumps(content))
await workspace.plugins.install(draft["path"])""",
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Enables the already admitted draft at its exact version; no installer runs.",
)
def _enable():
    return execute_python_turn(
        "Enable it after the person stored the secret.",
        f"await workspace.plugins.enable({_NAME!r}, {_VERSION!r})\nNone",
    )


async def test_the_refusal_names_a_secret_that_makes_the_plugin_enable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    responses = ("Ready.", _install(), "It needs a key.", _enable(), "Enabled.")
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        open_lane_host(store_root) as host,
    ):
        created = await host.http.post(
            "/api/v1/contexts",
            headers=headers("needy", "needy"),
            json={
                "instructions": "Add the vendor Plugin.",
                "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
            },
        )
        assert created.status_code == 200, created.text
        context_id = str(created.json()["context_id"])
        permissions = f"/ui-api/v1/contexts/{context_id}/permissions"
        current = await host.http.get(permissions)
        binding = PluginBindingPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=ContextId(context_id),
            package_name=_NAME,
        )
        granted = await host.http.patch(
            permissions,
            headers=headers("grant", "grant"),
            json={
                "expected_revision": current.json()["revision"],
                "permissions": {
                    "rules": [
                        {
                            "object": binding.model_dump(mode="json"),
                            "level": "read_write",
                            "lifetime": "continuing",
                        }
                    ]
                },
            },
        )
        assert granted.status_code == 200, granted.text
        await allow_instance_leavings(
            host.http, (("plugin-change", _NAME),), idempotency_key="allow-change"
        )
        await converse(host, context_id, "Install it.")
        # What the model reads as the result of its code.
        told = json.loads(inference.received_payloads[2]["messages"][-1]["content"])

        stored = await host.http.patch(
            f"/ui-api/v1/settings/instance/secrets/{_FIELD}",
            headers=headers("store", "store"),
            json={"decision": "bind", "value": "fixture-value"},
        )
        assert stored.status_code == 200, stored.text
        await converse(host, context_id, "I stored the secret.")
        state = await view_context(
            host_server_state(host.app).services.runtime, context_id
        )

    refused, enabled = state.code_run_ends
    assert refused.outcome is CodeRunOutcome.FAILED
    refusal = told["traceback"].splitlines()[-1]
    assert repr(_FIELD) in refusal
    assert "Settings > Secrets" in refusal
    assert enabled.outcome is CodeRunOutcome.SUCCEEDED, enabled.traceback
