"""Context Plugin and secret disablements survive a real Host restart."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.host_context_observation import PARK_PROGRAM, wait_for_parked
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.json_narrowing import as_dict
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_OPEN_RUN = execute_python_turn(
    "Open a Context before recording local disablements.",
    PARK_PROGRAM,
)


async def _open_context(host: LaneHost) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Open a Context for disablement recovery.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("scope-disablement-context-run"),
    )
    assert isinstance(created, Success), created
    context_id = ContextId(created.unwrap().context_id)
    await wait_for_parked(host_server_state(host.app), context_id=str(context_id))
    return context_id


async def _bind_plugin(
    host: LaneHost,
    context_id: ContextId,
    name: str,
    *,
    key: str,
) -> None:
    package = next(
        item
        for item in builtin_plugin_package_snapshot()
        if str(item.manifest.name) == name
    )
    listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/plugins")
    assert listed.status_code == 200, listed.text
    revision = listed.json()["revision"]
    binding = next(item for item in listed.json()["bindings"] if item["name"] == name)
    if binding["binding"] is not None:
        return
    response = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/{name}/binding",
        json={
            "expected_revision": revision,
            "decision": "bind",
            "version": str(package.manifest.version),
        },
        headers=headers(f"{key}-request", key),
    )
    assert response.status_code == 200, response.text


async def _disable_plugin(
    host: LaneHost, context_id: ContextId, name: str, *, key: str
) -> None:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/plugins")
    assert response.status_code == 200, response.text
    disabled = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/plugins/{name}/binding",
        json={
            "expected_revision": response.json()["revision"],
            "decision": "disable",
        },
        headers=headers(f"{key}-request", key),
    )
    assert disabled.status_code == 200, disabled.text


async def _settings(host: LaneHost, context_id: ContextId) -> dict[str, object]:
    response = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/settings",
        params={"surface_kind": "web-browser"},
        headers=headers("scope-disablement-settings-read"),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _secret_local_state(document: dict[str, object], name: str) -> dict[str, object]:
    fields = document["fields"]
    if not isinstance(fields, list):
        raise TypeError("settings document has no field list")
    locators = next(
        as_dict(field, description="settings field")
        for field in fields
        if isinstance(field, dict) and field.get("key") == "secrets.locators"
    )
    local = locators["local_value"]
    if not isinstance(local, list):
        raise TypeError("secret locator local_value is not a list")
    return next(
        as_dict(entry, description="secret locator entry")
        for entry in local
        if isinstance(entry, dict) and entry.get("key") == name
    )


def _disabled_names(view: dict[str, object]) -> frozenset[str]:
    bindings = view["bindings"]
    if not isinstance(bindings, list):
        raise TypeError("Context Plugin response has no bindings")
    return frozenset(
        str(binding["name"])
        for binding in bindings
        if isinstance(binding, dict) and binding.get("disabled") is True
    )


@pytest.mark.anyio
async def test_context_disablement_survives_real_host_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_OPEN_RUN,)):
        async with open_lane_host(store_root) as host:
            context_id = await _open_context(host)
            await _bind_plugin(
                host, context_id, "tool-web", key="scope-disablement-web-bind"
            )
            await _bind_plugin(
                host, context_id, "tool-shell", key="scope-disablement-shell-bind"
            )

            settings = await _settings(host, context_id)
            secret_bound = await host.http.patch(
                f"/ui-api/v1/contexts/{context_id}/secrets/CONTEXT_TOKEN",
                json={
                    "expected_revision": settings["revision"],
                    "decision": "bind",
                    "value": "scope-test-secret",
                },
                headers=headers(
                    "scope-disablement-secret-bind",
                    "scope-disablement-secret-bind-key",
                ),
            )
            assert secret_bound.status_code == 200, secret_bound.text

            settings = await _settings(host, context_id)
            secret_disabled = await host.http.patch(
                f"/ui-api/v1/contexts/{context_id}/secrets/CONTEXT_TOKEN",
                json={
                    "expected_revision": settings["revision"],
                    "decision": "disable",
                },
                headers=headers(
                    "scope-disablement-secret-disable",
                    "scope-disablement-secret-disable-key",
                ),
            )
            assert secret_disabled.status_code == 200, secret_disabled.text

            await _disable_plugin(
                host, context_id, "tool-web", key="scope-disablement-web-disable"
            )
            await _disable_plugin(
                host, context_id, "tool-shell", key="scope-disablement-shell-disable"
            )
            live_plugins = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/plugins",
                headers=headers("scope-disablement-live-plugins"),
            )
            live_settings = await _settings(host, context_id)
            assert live_plugins.status_code == 200, live_plugins.text
            assert _disabled_names(live_plugins.json()) >= {"tool-web", "tool-shell"}
            assert (
                _secret_local_state(live_settings, "CONTEXT_TOKEN")["local_decision"]
                == "disable"
            )

    async with open_lane_host(store_root) as restarted:
        recovered_plugins = await restarted.http.get(
            f"/ui-api/v1/contexts/{context_id}/plugins",
            headers=headers("scope-disablement-recovered-plugins"),
        )
        recovered_settings = await _settings(restarted, context_id)
        assert recovered_plugins.status_code == 200, recovered_plugins.text
        assert _disabled_names(recovered_plugins.json()) >= {"tool-web", "tool-shell"}
        assert (
            _secret_local_state(recovered_settings, "CONTEXT_TOKEN")["local_decision"]
            == "disable"
        )
