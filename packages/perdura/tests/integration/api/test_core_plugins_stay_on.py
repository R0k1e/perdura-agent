"""Core plugins stay enabled and a plugin others depend on is not disabled."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.host_context_observation import (
    PARK_PROGRAM,
    wait_for_context_state,
    wait_for_parked,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import (
    allow_instance_leavings,
    create_agent_context,
    patch_context_permission_rules,
)
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PluginBindingPermissionObject,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_PARK = (execute_python_turn("Park for plugin disablement.", PARK_PROGRAM),)
CORE = (
    "primitives",
    "tool-context",
    "tool-events",
    "tool-file",
    "tool-work",
    "plugin",
)


async def _open_parked_context(host: LaneHost, key: str) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Open a Context for plugin disablement.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    context_id = ContextId(created.unwrap().context_id)
    await wait_for_parked(host_server_state(host.app), context_id=str(context_id))
    return context_id


async def _plugins(host: LaneHost, context_id: ContextId) -> dict[str, object]:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/plugins")
    assert response.status_code == 200, response.text
    return response.json()


async def _binding(
    host: LaneHost,
    context_id: ContextId,
    name: str,
    decision: str,
    *,
    key: str,
):
    view = await _plugins(host, context_id)
    body: dict[str, object] = {
        "expected_revision": view["revision"],
        "decision": decision,
    }
    if decision == "bind":
        package = next(
            item
            for item in builtin_plugin_package_snapshot()
            if str(item.manifest.name) == name
        )
        body["version"] = str(package.manifest.version)
    return await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/{name}/binding",
        json=body,
        headers=headers(f"{key}-request", key),
    )


def _inferences_settled(state: ContextState, count: int) -> bool:
    facts = inference_read_facts(state)
    return (
        len(facts) == count
        and all(fact.phase in SETTLED_RUN_PHASES for fact in facts)
        and state.code_runs.active_inference() is None
    )


def _is_disabled(view: dict[str, object], name: str) -> bool:
    bindings = view["bindings"]
    assert isinstance(bindings, list)
    return any(
        isinstance(item, dict) and item["name"] == name and item["disabled"] is True
        for item in bindings
    )


@pytest.mark.parametrize("name", CORE)
async def test_a_core_plugin_is_not_disabled_from_the_dashboard(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path / "instance", monkeypatch, _PARK):
        async with open_lane_host(tmp_path / "instance") as host:
            context_id = await _open_parked_context(host, f"core-{name}-open")
            await _binding(host, context_id, name, "bind", key=f"core-{name}-bind")
            refused = await _binding(
                host, context_id, name, "disable", key=f"core-{name}-disable"
            )
            assert refused.status_code == 409, refused.text
            assert refused.json()["detail"]["detail"]["reason"] == "core"
            assert not _is_disabled(await _plugins(host, context_id), name)


@pytest.mark.parametrize("name", [*CORE, "tool-web"])
async def test_a_builtin_is_not_deactivated_at_the_instance(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path / "instance", monkeypatch, _PARK):
        async with open_lane_host(tmp_path / "instance") as host:
            refused = await host.http.post(
                f"/ui-api/v1/plugins/{name}/deactivate",
                headers=headers(f"deactivate-{name}", f"deactivate-{name}-key"),
            )
            assert refused.status_code == 409, refused.text
            catalog = (await host.http.get("/ui-api/v1/plugins/catalog")).json()
            held = {item["name"] for item in catalog["bindings"]["instance"]}
            assert name in held


async def test_a_plugin_others_depend_on_is_disabled_after_its_dependents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path / "instance", monkeypatch, _PARK):
        async with open_lane_host(tmp_path / "instance") as host:
            context_id = await _open_parked_context(host, "dependency-open")
            for name in ("im", "weixin", "tool-web"):
                bound = await _binding(
                    host, context_id, name, "bind", key=f"dependency-bind-{name}"
                )
                assert bound.status_code == 200, bound.text
            refused = await _binding(
                host, context_id, "im", "disable", key="dependency-im-first"
            )
            assert refused.status_code == 409, refused.text
            detail = refused.json()["detail"]["detail"]
            assert detail["reason"] == "dependents"
            assert detail["dependents"] == ["weixin"]
            assert not _is_disabled(await _plugins(host, context_id), "im")
            for name in ("weixin", "im", "tool-web"):
                disabled = await _binding(
                    host, context_id, name, "disable", key=f"dependency-off-{name}"
                )
                assert disabled.status_code == 200, disabled.text
            view = await _plugins(host, context_id)
            assert all(
                _is_disabled(view, name) for name in ("weixin", "im", "tool-web")
            )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed script attempts only denied core-plugin toggles and makes no process or package changes.",
)
async def test_the_agent_cannot_disable_a_core_plugin_and_keeps_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = execute_python_turn(
        "Try to disable every core plugin.",
        "refused = []\n"
        f"for name in {list(CORE)!r}:\n"
        "    try:\n"
        "        await workspace.plugins.disable(name)\n"
        "    except OperationFailed:\n"
        "        refused.append(name)\n"
        f"assert len(refused) == {len(CORE)}\n" + return_expression("{}"),
    )
    second = execute_python_turn(
        "Continue after the refusals.", return_expression("{}")
    )
    async with scripted_inference(
        tmp_path / "instance", monkeypatch, (first, second)
    ) as inference:
        async with open_lane_host(tmp_path / "instance") as host:

            async def configure(created) -> None:
                await patch_context_permission_rules(
                    host.http,
                    created.context_id,
                    PermissionRulesDraft(
                        rules=tuple(
                            ObjectPermissionRuleDraft(
                                object=PluginBindingPermissionObject(
                                    instance_id=LOCAL_INSTANCE_ID,
                                    context_id=ContextId(created.context_id),
                                    package_name=name,
                                ),
                                level=PermissionLevel.READ_WRITE,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            )
                            for name in CORE
                        )
                    ),
                    idempotency_key="core-plugin-authority",
                )
                await allow_instance_leavings(
                    host.http,
                    tuple(("plugin-change", name) for name in CORE),
                    idempotency_key="core-plugin-leavings",
                )

            created = await create_agent_context(
                host.sdk,
                "Try the core plugins",
                inference=inference,
                configure_created=configure,
                idempotency_key="core-agent",
            )
            context_id = created.context_id
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: _inferences_settled(state, 1),
                what="the first inference succeeding",
            )
            posted = await host.http.post(
                f"/api/v1/contexts/{context_id}/channels/"
                f"{operator_channel_id(ContextId(context_id))}/messages",
                json={"message": "Carry on"},
                headers=headers("core-follow-up", "core-follow-up"),
            )
            assert posted.status_code == 200, posted.text
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: _inferences_settled(state, 2),
                what="the follow-up inference settling",
            )
            runs = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
            assert [row["phase"] for row in runs.json()["items"]] == [
                "succeeded",
                "succeeded",
            ]
            plugins = await host.http.get(f"/ui-api/v1/contexts/{context_id}/plugins")
            assert not any(_is_disabled(plugins.json(), name) for name in CORE)
