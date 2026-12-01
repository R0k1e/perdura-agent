from __future__ import annotations

from perdura.abi.plugin.web_search_configuration import WebSearchSettingsView


def default_web_search_settings() -> WebSearchSettingsView:
    return WebSearchSettingsView(
        providers=(),
        configured_keys=(),
    )
