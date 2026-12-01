from __future__ import annotations

import pytest
from perdura.abi.plugin.configuration import PluginConfigEditorKind
from perdura.contracts.dashboard.plugins import DashboardPluginConfigView
from pydantic import TypeAdapter, ValidationError

_CONFIG_VIEW = TypeAdapter(DashboardPluginConfigView)


def _base_payload(editor_kind: PluginConfigEditorKind) -> dict[str, object]:
    return {
        "name": "sample",
        "version": "1.2.3",
        "owner_kind": "instance",
        "owner_id": "local",
        "editor_kind": editor_kind.value,
        "config_state": "ready",
        "read_only": False,
        "required": [],
        "optional": [],
        "runtime_view": None,
    }


@pytest.mark.parametrize(
    ("editor_kind", "values", "runtime_view"),
    (
        (PluginConfigEditorKind.GENERIC, {"region": "us-east"}, None),
        (
            PluginConfigEditorKind.BROWSER,
            {"backend": "playwright_chromium", "headless": True, "has_touch": False},
            None,
        ),
        (
            PluginConfigEditorKind.IM,
            {
                "profiles": [
                    {
                        "enabled": True,
                        "name": "main",
                        "fields": {},
                        "secret_refs": {"token": "gateway.telegram.main.token"},
                    }
                ]
            },
            {
                "profiles": [
                    {
                        "enabled": True,
                        "name": "main",
                        "fields": {},
                        "secret_refs": {"token": "gateway.telegram.main.token"},
                        "connection_status": "ready",
                        "connection_guide": "",
                        "ingress_mechanisms": ["polling"],
                        "inbound_supported": True,
                        "outbound_supported": True,
                        "attachment_supported": False,
                        "reply_addressable": True,
                        "connection_failure_stage": "",
                        "connection_failure_type": "",
                        "connection_failure_message": "",
                    }
                ]
            },
        ),
        (
            PluginConfigEditorKind.MCP,
            {
                "servers": [
                    {
                        "name": "docs",
                        "command": "mcp-docs",
                        "args": [],
                        "transport": "stdio",
                    }
                ]
            },
            None,
        ),
        (
            PluginConfigEditorKind.WEB_SEARCH,
            {
                "providers": ["jina"],
                "configured_keys": ["jina_api_key"],
                "ready_providers": ["jina"],
            },
            None,
        ),
    ),
)
def test_plugin_config_boundary_validates_each_produced_editor_variant(
    editor_kind: PluginConfigEditorKind,
    values: dict[str, object],
    runtime_view: dict[str, object] | None,
) -> None:
    payload = {
        **_base_payload(editor_kind),
        "values": values,
        "runtime_view": runtime_view,
    }

    view = _CONFIG_VIEW.validate_python(payload)

    assert view.editor_kind is editor_kind
    assert view.name == "sample"
    assert view.version == "1.2.3"
    assert view.read_only is False


def test_plugin_config_boundary_exposes_exactly_the_five_produced_variants() -> None:
    assert tuple(kind.value for kind in PluginConfigEditorKind) == (
        "generic",
        "browser",
        "im",
        "mcp",
        "web_search",
    )


def test_plugin_config_boundary_rejects_unknown_variant() -> None:
    payload = {
        **_base_payload(PluginConfigEditorKind.GENERIC),
        "editor_kind": "unsupported",
        "values": {},
    }

    with pytest.raises(ValidationError, match="union_tag_invalid"):
        _CONFIG_VIEW.validate_python(payload)


def test_plugin_config_boundary_rejects_invalid_specialized_values() -> None:
    payload = {
        **_base_payload(PluginConfigEditorKind.BROWSER),
        "values": {
            "backend": "playwright_chromium",
            "headless": "sometimes",
            "has_touch": False,
        },
    }

    with pytest.raises(ValidationError, match=r"headless"):
        _CONFIG_VIEW.validate_python(payload)


def test_web_search_config_boundary_rejects_config_carried_secret_inputs() -> None:
    # Secrets no longer ride the config view: the write-only key inputs are gone,
    # and extra="forbid" rejects any attempt to smuggle them through config values.
    payload = {
        **_base_payload(PluginConfigEditorKind.WEB_SEARCH),
        "values": {
            "providers": ["jina"],
            "configured_keys": [],
            "ready_providers": [],
            "jina_api_key": "new-key",  # pragma: allowlist secret
        },
    }

    with pytest.raises(ValidationError, match="jina_api_key"):
        _CONFIG_VIEW.validate_python(payload)


def test_web_search_dashboard_view_rejects_failover() -> None:
    payload = {
        **_base_payload(PluginConfigEditorKind.WEB_SEARCH),
        "values": {
            "providers": ["jina"],
            "configured_keys": [],
            "ready_providers": [],
            "failover": True,
        },
    }

    with pytest.raises(ValidationError, match="failover"):
        _CONFIG_VIEW.validate_python(payload)
