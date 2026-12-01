"""Cross-platform behavior of the canonical llm-wiki plugin loader."""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_builtin_plugin
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher


def test_llm_wiki_loads_through_the_builtin_plugin_boundary() -> None:
    registry = PluginRegistry()
    context = PluginContext(
        plugin_name="llm-wiki",
        egress=host_configured_egress,
        registry=registry,
        driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
    )

    statuses = register_builtin_plugin(context, "llm-wiki")

    assert len(statuses) == 1
    assert statuses[0].status is PluginLoadStatus.LOADED, statuses[0].diagnostics
    assert sorted(registry.memory_providers) == ["llm-wiki"]


pytestmark = pytest.mark.contract_family("runtime.memory")
