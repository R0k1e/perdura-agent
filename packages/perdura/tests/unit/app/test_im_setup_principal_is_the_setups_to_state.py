"""Who completed an IM connection's setup is written by the setup, not the Agent."""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot, builtin_registry
from perdura.app.plugin.configuration import reject_operator_owned_plugin_fields


def test_the_agent_plane_cannot_state_who_completed_an_im_setup() -> None:
    registry = builtin_registry()
    weixin = next(
        package
        for package in builtin_plugin_package_snapshot()
        if package.manifest.name == "weixin"
    )

    with pytest.raises(ValueError):
        reject_operator_owned_plugin_fields(
            registry,
            weixin,
            params={"profiles": [{"name": "main", "setup_principal": "someone"}]},
            provider_owner="weixin",
        )
    reject_operator_owned_plugin_fields(
        registry,
        weixin,
        params={"profiles": [{"name": "main", "enabled": True}]},
        provider_owner="weixin",
    )
