"""Context Plugin editors can read and resend their own local configuration."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.json_narrowing import as_dict
from helpers.queued_inference import scripted_inference
from helpers.tool_sandbox_lane_support import json_object, observed_once
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.bootstrap import application_host
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
    open_builtin_plugin_package_snapshot,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from returns.result import Success

# Every editor round trip is one facet of one Host: one Context serves the
# editors, and a second Context is its isolation witness.
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("public.api"),
    pytest.mark.xdist_group("plugin-config-editors"),
]

_VERSION = "1.0.0"
# Complete the opening inference without submitting work, leaving the Context
# available for configuration edits.
_OPEN_CONTEXT = "Ready for configuration."


def _canonical(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _server(name: str) -> dict[str, object]:
    return {"name": name, "command": name, "args": [], "transport": "stdio"}


def _profile(name: str, *, token: str) -> dict[str, object]:
    return {
        "enabled": True,
        "name": name,
        "fields": {"poll_timeout": "30", "token": token},
        "secret_refs": {},
    }


def _profile_for_platform(platform: str, name: str) -> dict[str, object]:
    fields: dict[str, str] = {}
    if platform == "email":
        fields = {
            "email_address": f"{name}@example.test",
            "imap_host": "imap.example.test",
            "imap_port": "993",
            "smtp_host": "smtp.example.test",
            "smtp_port": "587",
            "username": name,
            "password": "opaque-password",  # pragma: allowlist secret
        }
    if platform == "telegram":
        fields = {"token": "123456:ABCDEF", "poll_timeout": "30"}
    return {"enabled": True, "name": name, "fields": fields, "secret_refs": {}}


async def _bind_plugin(host: LaneHost, context_id: ContextId, name: str) -> int:
    path = f"/ui-api/v1/contexts/{context_id}/plugins"
    listed = await host.http.get(path)
    assert listed.status_code == 200, listed.text
    result = listed.json()
    binding = next(item for item in result["bindings"] if item["name"] == name)
    if binding["binding"] is not None:
        return result["revision"]

    catalog = await host.http.get("/ui-api/v1/plugins/catalog")
    assert catalog.status_code == 200, catalog.text
    package = next(item for item in catalog.json()["packages"] if item["name"] == name)

    response = await host.http.patch(
        f"{path}/{name}/binding",
        json={
            "expected_revision": result["revision"],
            "decision": "bind",
            "version": package["latest_version"],
        },
        headers={
            "X-Request-ID": f"plugin-config-bind-{name}",
            "Idempotency-Key": f"plugin-config-bind-{name}",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["revision"]


async def _read_config(
    host: LaneHost, context_id: ContextId, name: str
) -> dict[str, object]:
    response = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/plugins/{name}/config"
    )
    assert response.status_code == 200, response.text
    result = response.json()
    config = result["config"]
    assert result["context_id"] == str(context_id)
    assert result["run_id"] is None
    assert config["owner_kind"] == "context"
    return result


async def _write_config(
    host: LaneHost,
    context_id: ContextId,
    name: str,
    *,
    expected_revision: int,
    values: dict[str, object],
    removals: list[dict[str, str]] | None = None,
    key: str,
) -> dict[str, object]:
    response = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/{name}/config",
        json={
            "expected_revision": expected_revision,
            "values": values,
            "removals": [] if removals is None else removals,
        },
        headers={"X-Request-ID": key, "Idempotency-Key": key},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _round_trip(
    host: LaneHost,
    context_id: ContextId,
    *,
    name: str,
    values: dict[str, object],
    key: str,
) -> JsonObject:
    revision = await _bind_plugin(host, context_id, name)
    first = await _write_config(
        host,
        context_id,
        name,
        expected_revision=revision,
        values=values,
        key=f"{key}-context-config-write",
    )
    before = as_dict(first["config"], description="first Plugin configuration")
    local_values = before["local_values"]
    assert isinstance(local_values, dict)
    removals = before["removals"]
    assert isinstance(removals, list)

    resent = await _write_config(
        host,
        context_id,
        name,
        expected_revision=first["revision"],
        values=local_values,
        removals=removals,
        key=f"{key}-context-config-resend",
    )
    after = as_dict(resent["config"], description="resent Plugin configuration")
    assert _canonical(after["local_values"]) == _canonical(local_values), name
    assert _canonical(after["removals"]) == _canonical(removals), name
    assert _canonical(after["values"]) == _canonical(before["values"]), name
    assert _canonical(after["inherited_sources"]) == _canonical(
        before["inherited_sources"]
    ), name
    return json_object(before, context="Plugin round trip view")


_IM_PLATFORMS = ("email", "feishu", "telegram", "weixin")


def _write_generic_package(root: Path) -> Path:
    source = root / "generic-package" / "generic-config"
    extension = source / "dev.perdura"
    extension.mkdir(parents=True)
    (extension / "plugin.py").write_text("def register(ctx):\n    return None\n")
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "generic-config",
                "version": "1.0.0",
                "description": "Generic configuration fixture",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                        "config": {
                            "optional": [
                                {
                                    "name": "batch_size",
                                    "format": "integer",
                                    "default": "10",
                                }
                            ]
                        },
                    }
                },
            }
        )
    )
    return source


async def _editors_observation(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    source = _write_generic_package(root)

    @contextmanager
    def fixture_snapshot(
        package_roots: PluginPackageRootStore,
        packages: tuple[CanonicalPluginPackage, ...],
    ):
        with open_builtin_plugin_package_snapshot(package_roots, packages) as current:
            with open_builtin_plugin_package_snapshot(
                package_roots, packages=canonical_builtin_plugin_packages(source.parent)
            ) as extra:
                yield (*current, *extra)

    monkeypatch.setattr(
        application_host, "open_builtin_plugin_package_snapshot", fixture_snapshot
    )
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_OPEN_CONTEXT, _OPEN_CONTEXT)
    ):
        async with open_lane_host(store_root) as host:
            contexts: list[ContextId] = []
            for index in range(2):
                result = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions=f"Open Context {index} for Plugin configuration.",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey(f"plugin-config-context-{index}"),
                )
                assert isinstance(result, Success), result
                context_id = ContextId(result.unwrap().context_id)
                opened = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(context_id),
                    predicate=lambda state: any(
                        note.text == _OPEN_CONTEXT for note in state.code_runs.notes
                    )
                    and bool(state.runs)
                    and state.runs[-1].phase
                    in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
                    what="the configured Context to finish its opening inference",
                )
                assert opened.runs[-1].phase is RunPhase.SUCCEEDED, opened.runs[
                    -1
                ].error
                assert opened.record.lifecycle is ContextLifecycle.OPEN
                contexts.append(context_id)
            editors, witness = contexts

            # The rejected half-filled connection and the isolation witness run
            # before any editor writes Telegram profiles into `editors`.
            revision = await _bind_plugin(host, editors, "telegram")
            incomplete = await host.http.patch(
                f"/ui-api/v1/contexts/{editors}/plugins/telegram/config",
                json={
                    "expected_revision": revision,
                    "values": {
                        "profiles": [
                            {
                                "enabled": True,
                                "name": "ops",
                                "fields": {"poll_timeout": "30"},
                                "secret_refs": {},
                            }
                        ]
                    },
                    "removals": [],
                },
                headers={
                    "X-Request-ID": "telegram-context-incomplete",
                    "Idempotency-Key": "telegram-context-incomplete",
                },
            )
            incomplete_read_back = await _read_config(host, editors, "telegram")

            witness_revision = await _bind_plugin(host, witness, "telegram")
            await _write_config(
                host,
                witness,
                "telegram",
                expected_revision=witness_revision,
                values={"profiles": [_profile("first", token="1:FIRST")]},
                key="telegram-first-context-config",
            )
            written_view = await _read_config(host, witness, "telegram")
            other_view = await _read_config(host, editors, "telegram")

            editor_values: dict[str, tuple[str, dict[str, object]]] = {
                "generic": ("generic-config", {"batch_size": 42}),
                "browser": (
                    "tool-browser",
                    {
                        "backend": "playwright_chromium",
                        "headless": False,
                        "has_touch": True,
                    },
                ),
                "web": ("tool-web", {"providers": ["tavily"]}),
                "mcp": ("tool-mcp", {"servers": [_server("local")]}),
                "gateway": (
                    "telegram",
                    {"profiles": [_profile("local", token="2:LOCAL")]},
                ),
                **{
                    f"im-{platform}": (
                        platform,
                        {"profiles": [_profile_for_platform(platform, "local")]},
                    )
                    for platform in _IM_PLATFORMS
                },
            }
            round_trips: JsonObject = {}
            for facet, (name, values) in editor_values.items():
                round_trips[facet] = await _round_trip(
                    host, editors, name=name, values=values, key=facet
                )
    return json_object(
        {
            "round_trips": round_trips,
            "incomplete_status": incomplete.status_code,
            "incomplete_text": incomplete.text,
            "incomplete_read_back": incomplete_read_back,
            "written_view": written_view,
            "other_view": other_view,
        },
        context="Plugin local round trips",
    )


async def _observed_editors(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "plugin-config-editors",
        lambda attempt_root: _editors_observation(attempt_root, monkeypatch),
    )


async def _first_write(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, facet: str
) -> dict[str, object]:
    observation = await _observed_editors(module_temp_root, monkeypatch)
    return as_dict(
        as_dict(observation["round_trips"], description="round trips")[facet],
        description=f"{facet} first Plugin configuration",
    )


async def test_generic_context_plugin_editor_round_trips_its_local_payload(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _first_write(module_temp_root, monkeypatch, "generic")
    assert before["local_values"] == {"batch_size": 42}
    assert before["inherited_sources"] == []


async def test_browser_context_plugin_editor_round_trips_its_local_payload(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _first_write(module_temp_root, monkeypatch, "browser")
    assert before["local_values"] == {
        "backend": "playwright_chromium",
        "headless": False,
        "has_touch": True,
    }


async def test_web_search_context_plugin_editor_round_trips_its_local_payload(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _first_write(module_temp_root, monkeypatch, "web")
    assert before["local_values"] == {"providers": ["tavily"]}


async def test_mcp_context_plugin_editor_round_trips_its_local_payload(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _first_write(module_temp_root, monkeypatch, "mcp")
    assert [server["name"] for server in before["local_values"]["servers"]] == ["local"]


async def test_gateway_context_plugin_editor_round_trips_its_local_payload(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _first_write(module_temp_root, monkeypatch, "gateway")
    assert [profile["name"] for profile in before["local_values"]["profiles"]] == [
        "local"
    ]


async def test_gateway_context_plugin_rejects_a_half_filled_connection(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observation = await _observed_editors(module_temp_root, monkeypatch)
    incomplete_status = observation["incomplete_status"]
    assert isinstance(incomplete_status, int)
    assert incomplete_status >= 400, observation["incomplete_text"]
    read_back = as_dict(observation["incomplete_read_back"], description="read back")
    assert read_back["config"]["values"].get("profiles", []) == []


async def test_context_plugin_configuration_is_isolated_between_contexts(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observation = await _observed_editors(module_temp_root, monkeypatch)
    first_view = as_dict(observation["written_view"], description="written view")
    second_view = as_dict(observation["other_view"], description="other view")
    assert [
        item["name"] for item in first_view["config"]["local_values"]["profiles"]
    ] == ["first"]
    assert second_view["config"]["local_values"].get("profiles", []) == []


@pytest.mark.parametrize("platform", _IM_PLATFORMS)
async def test_context_im_editor_round_trips_every_builtin_platform(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    before = await _first_write(module_temp_root, monkeypatch, f"im-{platform}")
    assert before["local_values"]["profiles"][0]["name"] == "local"
    _value_to_redact_1 = "opaque-password"
    assert _value_to_redact_1 not in _canonical(before)
