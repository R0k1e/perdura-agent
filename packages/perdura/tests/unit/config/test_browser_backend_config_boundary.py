from __future__ import annotations

import pytest
from perdura.abi.plugin.browser import (
    BrowserBackend,
    BrowserSettingsPatch,
    browser_backend,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.plugins.builtin.browser.config_provider import BrowserPluginConfigProvider
from perdura.plugins.builtin.browser.runtime_settings import read_browser_runtime_config
from pydantic import ValidationError


class _RuntimeConfig:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == "tool-browser"
        return self._payload

    def read_secret_values(self) -> dict[str, str]:
        return {}


def _browser_manifest() -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "tool-browser",
            "version": "0.0.0",
            "description": "Browser plugin test manifest",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )


def test_browser_settings_rejects_unknown_backend() -> None:
    with pytest.raises(ValidationError) as exc_info:
        BrowserSettingsPatch.model_validate({"backend": "playwright_firefox"})

    message = str(exc_info.value)
    assert "backend" in message
    assert "playwright_firefox" in message
    assert "allowed=('playwright_chromium',)" in message


def test_browser_backend_parser_reports_location_field_value_and_allowed() -> None:
    with pytest.raises(ValueError) as exc_info:
        browser_backend("playwright_firefox")

    message = str(exc_info.value)
    assert "perdura.abi.plugin.browser.browser_backend" in message
    assert "field='browser.backend'" in message
    assert "value='playwright_firefox'" in message
    assert "allowed=('playwright_chromium',)" in message


def test_browser_runtime_config_reader_rejects_committed_unknown_backend() -> None:
    service = _RuntimeConfig(
        payload={
            "backend": "playwright_firefox",
            "headless": False,
        },
    )

    with pytest.raises(ValueError) as exc_info:
        read_browser_runtime_config(service)

    message = str(exc_info.value)
    assert "read_browser_runtime_settings" in message
    assert "field='tool-browser.backend'" in message
    assert "value='playwright_firefox'" in message


def test_browser_runtime_config_reader_returns_enum_backend() -> None:
    service = _RuntimeConfig(
        payload={
            "backend": "playwright_chromium",
            "headless": False,
        },
    )

    browser_config = read_browser_runtime_config(service)

    assert browser_config.backend is BrowserBackend.PLAYWRIGHT_CHROMIUM
    assert browser_config.headless is False


def test_browser_plugin_config_provider_rejects_unknown_backend() -> None:
    provider = BrowserPluginConfigProvider()
    manifest = _browser_manifest()
    normalized = provider.normalize(
        manifest=manifest,
        values={
            "backend": "playwright_chromium",
            "headless": False,
        },
    )

    with pytest.raises(ValueError) as exc_info:
        provider.normalize(
            manifest=manifest,
            values={"backend": "playwright_firefox"},
        )

    message = str(exc_info.value)
    assert "BrowserPluginConfigProvider.write" in message
    assert "field='tool-browser.backend'" in message
    assert "value='playwright_firefox'" in message
    assert normalized.payload == {
        "backend": "playwright_chromium",
        "headless": False,
        "has_touch": False,
    }


@pytest.mark.parametrize("has_touch", [False, True])
def test_touch_setting_survives_normalization_and_runtime_projection(
    has_touch: bool,
) -> None:
    provider = BrowserPluginConfigProvider()
    normalized = provider.normalize(
        manifest=_browser_manifest(), values={"has_touch": has_touch}
    )
    config = read_browser_runtime_config(_RuntimeConfig(normalized.payload))
    assert config.has_touch is has_touch
