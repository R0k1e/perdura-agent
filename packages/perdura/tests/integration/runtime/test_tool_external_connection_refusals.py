"""Inventory stays readable while direct disabled-adapter configuration refuses."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.queued_inference import execute_python_turn, written_report_return
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_object,
    observed_once,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.json import JsonObject
from perdura.contracts.dashboard.context_plugins import DashboardContextPluginListView
from perdura.contracts.dashboard.contexts import DashboardPersonalContextView
from perdura.primitive.identities import ContextId

_CONTEXT_PLUGIN_ACCESS_PROGRAM = execute_python_turn(
    "Checking configured profile access under the Context's selected bindings.",
    """def refusal(exc):
    return {
        "rejected": True,
        "type": type(exc).__name__,
        "message": str(exc)[:400],
    }

try:
    profiles = await comms.list_configured()
    configured_profiles = {"rejected": False, "count": len(profiles)}
except BaseException as exc:
    configured_profiles = refusal(exc)
report = {"configured_profiles": configured_profiles}
"""
    + written_report_return(),
)


async def _plugin_access_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    disable_adapter: bool,
) -> JsonObject:
    store_root = module_temp_root / "context-plugin-access" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_CONTEXT_PLUGIN_ACCESS_PROGRAM,),
        configure_dashboard=_disable_weixin_binding if disable_adapter else None,
    ) as (client, _inference):
        run = await execute_agent_program(
            client,
            "check configured profile access under admitted Context bindings",
            permissions=owned_context_permissions(),
        )

        return await read_written_json_object(
            store_root,
            ContextId(str(run.context_id)),
            context="Context plugin access run output",
        )


async def _disable_weixin_binding(dashboard: httpx.AsyncClient) -> None:
    personal_response = await dashboard.get("/ui-api/v1/personal-context")
    assert personal_response.status_code == 200, personal_response.text
    personal = DashboardPersonalContextView.model_validate(personal_response.json())
    binding_path = f"/ui-api/v1/contexts/{personal.context_id}/plugins"
    listing_response = await dashboard.get(binding_path)
    assert listing_response.status_code == 200, listing_response.text
    listing = DashboardContextPluginListView.model_validate(listing_response.json())
    disabled_response = await dashboard.patch(
        f"{binding_path}/weixin/binding",
        json={"expected_revision": listing.revision, "decision": "disable"},
        headers={"Idempotency-Key": "disable-weixin-for-config-access"},
    )
    assert disabled_response.status_code == 200, disabled_response.text
    disabled = DashboardContextPluginListView.model_validate(disabled_response.json())
    selected = next(item for item in disabled.bindings if item.name == "weixin")
    assert selected.disabled is True
    assert selected.binding is None
    config_response = await dashboard.get(f"{binding_path}/weixin/config")
    assert config_response.status_code == 404, config_response.text


# One worker for this file: its tests read Agent runs that `observed_once`
# computes at most once per module scratch root, so spreading them would run
# them again on every worker that receives one.
pytestmark = pytest.mark.xdist_group("context-plugin-access")


async def _observed_plugin_access(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    disable_adapter: bool,
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        f"context-plugin-access:{disable_adapter}",
        lambda attempt_root: _plugin_access_observation(
            attempt_root, monkeypatch, disable_adapter=disable_adapter
        ),
    )


@pytest.mark.anyio
async def test_bound_adapter_inventory_is_readable_without_configured_profiles(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_plugin_access(
        module_temp_root, monkeypatch, disable_adapter=False
    )

    inventory = json_object(report["configured_profiles"], context="plugin access")
    assert inventory == {"rejected": False, "count": 0}


@pytest.mark.anyio
async def test_disabled_adapter_config_is_refused_and_inventory_remains_readable(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_plugin_access(
        module_temp_root, monkeypatch, disable_adapter=True
    )
    inventory = json_object(report["configured_profiles"], context="plugin access")
    assert inventory == {"rejected": False, "count": 0}


pytestmark = [pytestmark, pytest.mark.contract_family("runtime.mcp")]
