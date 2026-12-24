"""A Context-owned Plugin credential is durable and frozen into a child inference."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_context_completion,
)
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import (
    allow_instance_leavings,
    json_object,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import PluginBindingPermissionObject
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]

_TEST_TELEGRAM_TOKEN = (
    "123456:CONTEXT-PLUGIN-INTEGRATION-SECRET"  # pragma: allowlist secret
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit configuration and enablement of the already registered builtin Telegram plugin at a repr-quoted version, admit a child, and write configuration identifiers as JSON; no package installer is emitted.",
)
def _configure_and_admit_child(version: str):
    return execute_python_turn(
        "Configure a Context Plugin and admit a child Run from that revision.",
        f"""binding = await workspace.plugins.enable("telegram", {version!r})
configured = await workspace.plugins.configure(
    "telegram",
    params={{
        "profiles": [
            {{
                "enabled": False,
                "name": "native-context",
                "fields": {{
                    "poll_timeout": "30",
                    "token": {_TEST_TELEGRAM_TOKEN!r},
                }},
                "secret_refs": {{}},
            }}
        ]
    }},
)
child = await agents.create(
    "Read the effective Telegram profile admitted with this child Context."
)
report = {{
    "context_id": str(me.context_id),
    "configuration_revision": configured["revision"],
    "configuration_owner_kind": configured["config"]["owner_kind"],
    "configuration_owner_id": configured["config"]["owner_id"],
    "child_context_id": str(child.context_id),
}}
from pathlib import Path
import json
(Path(me.agentdir) / "report.json").write_text(json.dumps(report), encoding="utf-8")
"""
        + return_expression("True"),
    )


_CHILD_READS_FROZEN_CONFIGURATION = execute_python_turn(
    "Report the child Run's Agent-visible frozen Plugin configuration.",
    """capabilities = await me.capabilities()
plugin = next(item for item in capabilities["plugins"] if item["name"] == "telegram")
profile = next(
    item
    for item in plugin["configuration"]
    if item["field_name"] == "profiles"
    and item["entry_key"] == "native-context"
)
report = {
    "context_id": capabilities["context_id"],
    "plugin_origin": plugin["origin"],
    "config_origin": profile["origin"],
    "entry_key": profile["entry_key"],
    "value": profile["value"],
    "withheld": profile["withheld"],
    "withheld_members": profile["withheld_members"],
}
"""
    + return_expression("report"),
)


def _telegram_version() -> str:
    package = next(
        item
        for item in builtin_plugin_package_snapshot()
        if str(item.manifest.name) == "telegram"
    )
    return str(package.manifest.version)


async def _read_shared_json(
    host: LaneHost,
    context_id: ContextId,
) -> JsonObject:
    response = await host.http.get(
        f"/api/v1/contexts/{context_id}/files/content",
        params={"root": "agent", "path": "report.json"},
    )
    assert response.status_code == 200, response.text
    return json_object(json.loads(response.content), context="parent Run report")


@pytest.mark.anyio
async def test_context_plugin_credentials_persist_and_are_frozen_for_child_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    responses = (
        OBSERVE_INPUT_PROGRAM,
        _configure_and_admit_child(_telegram_version()),
        OBSERVE_INPUT_PROGRAM,
        _CHILD_READS_FROZEN_CONFIGURATION,
    )

    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        inference.hold_first_response()
        async with open_lane_host(store_root) as host:
            try:
                started_result = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Configure a Context-owned Telegram credential and start its observer.",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("context-plugin-frozen-run"),
                )
                assert isinstance(started_result, Success), started_result
                parent = started_result.unwrap()
                permissions = await host.http.get(
                    f"/ui-api/v1/contexts/{parent.context_id}/permissions"
                )
                assert permissions.status_code == 200, permissions.text
                target = PluginBindingPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    context_id=ContextId(parent.context_id),
                    package_name="telegram",
                )
                granted = await host.http.patch(
                    f"/ui-api/v1/contexts/{parent.context_id}/permissions",
                    headers={"Idempotency-Key": "grant-context-telegram-binding"},
                    json={
                        "expected_revision": permissions.json()["revision"],
                        "permissions": {
                            "rules": [
                                {
                                    "object": target.model_dump(mode="json"),
                                    "level": "read_write",
                                    "lifetime": "continuing",
                                }
                            ]
                        },
                    },
                )
                assert granted.status_code == 200, granted.text
                await allow_instance_leavings(
                    host.http,
                    (("plugin-change", "telegram"),),
                    idempotency_key="always-allow-telegram",
                )
            finally:
                inference.release_first_response()
            parent_completed = await wait_for_context_completion(
                host.sdk, SDKContextId(parent.context_id)
            )
            assert isinstance(parent_completed, Success), parent_completed
            parent_report = await _read_shared_json(host, ContextId(parent.context_id))
            context_id = ContextId(parent_report["context_id"])
            child_context_id = ContextId(parent_report["child_context_id"])

            assert parent_report["configuration_owner_kind"] == "context"
            assert parent_report["configuration_owner_id"] == str(context_id)
            revision = parent_report["configuration_revision"]
            assert isinstance(revision, int) and revision > 0

            result = await wait_for_context_completion(
                host.sdk, SDKContextId(str(child_context_id))
            )
            child_state = host_server_state(host.app).services.runtime.resident_state(
                child_context_id
            )
            assert run_outcome(child_state).status is not RunOutcomeStatus.PENDING
            child_inference_id = inference_read_facts(child_state)[-1].inference_id
            child_admission = child_state.code_runs.inference_for_public_id(
                child_inference_id
            )
            assert child_admission is not None
            admitted_lineage = child_state.inference_configuration(
                child_admission.configuration_ref.sha256
            ).lineage
            admitted_parent = next(
                item for item in admitted_lineage if item.context_id == context_id
            )
            settled_parent_state = host_server_state(
                host.app
            ).services.runtime.resident_state(context_id)
            assert run_outcome(settled_parent_state).status is RunOutcomeStatus.RETURNED
            settled_parent = settled_parent_state.record
            # The Host may already be closing the returned parent, which moves
            # its revision past the one the child was admitted with.
            assert revision <= admitted_parent.revision <= settled_parent.revision
            if settled_parent.lifecycle is ContextLifecycle.OPEN:
                assert admitted_parent.revision == settled_parent.revision
            assert isinstance(result, Success), result
            child = result.unwrap()
            assert child.status is RunOutcomeStatus.RETURNED, child.error
            child_report = json_object(child.output, context="child Agent report")
            assert _TEST_TELEGRAM_TOKEN not in repr(child_report)

        async with open_lane_host(store_root) as reopened:
            response = await reopened.http.get(
                f"/ui-api/v1/contexts/{child_context_id}/plugins/telegram/config",
                params={"inference_id": str(child_inference_id)},
            )
            assert response.status_code == 200, response.text
            frozen_view = response.json()
            frozen_config = frozen_view["config"]

    agent_value = child_report["value"]
    assert child_report["context_id"] == str(child_context_id)
    assert child_report["entry_key"] == "native-context"
    assert child_report["config_origin"]["context_id"] == str(context_id)
    assert child_report["config_origin"]["revision"] == admitted_parent.revision
    assert isinstance(agent_value, dict)
    assert agent_value["enabled"] is False
    assert agent_value["name"] == "native-context"
    assert agent_value["fields"] == {"poll_timeout": "30"}
    assert child_report["withheld"] is False
    withheld = child_report["withheld_members"]
    assert isinstance(withheld, list)
    assert "secret_refs" in withheld

    assert frozen_view["context_id"] == str(child_context_id)
    assert frozen_view["inference_id"] == str(child_inference_id)
    assert frozen_view["lineage"] == [
        item.model_dump(mode="json") for item in admitted_lineage
    ]
    assert frozen_config["read_only"] is True
    assert frozen_config["owner_kind"] == "context"
    assert frozen_config["config_state"] == "ready"
    (frozen_profile,) = frozen_config["values"]["profiles"]
    assert frozen_profile["enabled"] is False
    assert frozen_profile["name"] == "native-context"
    assert frozen_profile["fields"] == {"poll_timeout": "30"}
    assert set(frozen_profile["secret_refs"]) == {"token"}
    assert frozen_profile["secret_refs"]["token"]
    assert _TEST_TELEGRAM_TOKEN not in response.text
