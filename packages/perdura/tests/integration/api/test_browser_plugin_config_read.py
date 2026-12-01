"""Bound browser configuration reads return settings without a runtime load."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_personal_context
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from perdura.abi.plugin.browser import BrowserConfig

pytestmark = pytest.mark.contract_family("public.api")

_PLUGIN = "tool-browser"


def _settings_from_authority(*, saved: bool) -> dict[str, object]:
    authority = BrowserConfig()
    if saved:
        return {
            "backend": authority.backend.value,
            "has_touch": not authority.has_touch,
            "headless": not authority.headless,
        }
    return {
        "backend": authority.backend.value,
        "has_touch": authority.has_touch,
        "headless": authority.headless,
    }


def test_bound_browser_config_read_uses_one_authority_and_stays_lightweight(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    defaults = _settings_from_authority(saved=False)
    saved = _settings_from_authority(saved=True)

    with open_test_http_sync_client(app) as client:
        catalog = client.get("/ui-api/v1/plugins/catalog")
        assert catalog.status_code == 200, catalog.text
        package = next(
            item for item in catalog.json()["packages"] if item["name"] == _PLUGIN
        )
        version = package["latest_version"]
        config_url = f"/ui-api/v1/plugins/{_PLUGIN}/{version}/config"

        loaded_before = set(sys.modules)
        empty = client.get(config_url)
        introduced = set(sys.modules) - loaded_before
        assert empty.status_code == 200, empty.text
        assert not any(
            name == "playwright" or name.startswith("playwright.")
            for name in introduced
        )
        assert "perdura.plugins.builtin.browser.driver" not in introduced
        assert "perdura.plugins.builtin.browser.playwright_launch" not in introduced
        empty_view = empty.json()
        assert empty_view["editor_kind"] == "browser"
        assert empty_view["read_only"] is False
        assert empty_view["values"] == defaults
        assert "stream_fps" not in empty_view["values"]

        portal = client.portal
        if portal is None:
            raise RuntimeError("The HTTP client has no active Host lifespan portal")
        portal.call(wait_for_personal_context, host_server_state(app).services)
        personal = client.get("/ui-api/v1/personal-context")
        assert personal.status_code == 200, personal.text
        context_id = personal.json()["context_id"]
        context_url = f"/ui-api/v1/contexts/{context_id}/plugins/{_PLUGIN}/config"
        empty_context = client.get(context_url)
        assert empty_context.status_code == 200, empty_context.text
        empty_context_view = empty_context.json()["config"]
        assert empty_context_view["editor_kind"] == "browser"
        assert empty_context_view["read_only"] is False
        assert empty_context_view["values"] == defaults
        assert empty_context_view["local_values"] == {}
        assert empty_context_view["inherited_sources"] == []

        written = client.post(
            config_url,
            json={"values": saved},
            headers={"Idempotency-Key": "browser-config-save"},
        )
        assert written.status_code == 200, written.text
        assert written.json()["values"] == saved

        stored = client.get(config_url)
        assert stored.status_code == 200, stored.text
        assert stored.json()["values"] == saved
        assert stored.json()["editor_kind"] == "browser"
        assert stored.json()["read_only"] is False

        inherited = client.get(context_url)
        assert inherited.status_code == 200, inherited.text
        inherited_view = inherited.json()["config"]
        assert inherited_view["values"] == saved
        assert inherited_view["local_values"] == {}
        assert sorted(
            (
                source["field_name"],
                source["entry_key"],
                source["owner_kind"],
                source["context_origin"],
            )
            for source in inherited_view["inherited_sources"]
        ) == sorted((field_name, None, "instance", None) for field_name in saved)

        # A builtin stays bound at the Instance; a Context disables it locally,
        # and that Context then reads no browser editor.
        listed = client.get(f"/ui-api/v1/contexts/{context_id}/plugins")
        assert listed.status_code == 200, listed.text
        disabled = client.patch(
            f"/ui-api/v1/contexts/{context_id}/plugins/{_PLUGIN}/binding",
            json={
                "expected_revision": listed.json()["revision"],
                "decision": "disable",
            },
            headers={"Idempotency-Key": "browser-config-disable"},
        )
        assert disabled.status_code == 200, disabled.text
        unbound = client.get(context_url)
        assert unbound.status_code == 404, unbound.text
        assert client.get(config_url).json()["editor_kind"] == "browser"
