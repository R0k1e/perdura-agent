"""The Agent catalog exposes Context capabilities and no pin tools."""

from __future__ import annotations

import perdura.abi.execution.run_owned_operations as run_owned_operations
from helpers.builtin_plugins import register_standard_plugins
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher

_RETIRED_CONTEXT_CALLS = frozenset({"context.pin", "context.unpin", "context.refresh"})


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(
                VFSDispatcher(),
                browser_driver=None,
            ),
        )
    )
    return registry


def test_the_catalog_exposes_canonical_context_tools_without_pin_tools() -> None:
    snapshot = _registry().build_tool_docs_snapshot()
    names = {spec.qualified_name for spec in snapshot.tool_specs}
    modules = set(snapshot.module_nodes)

    assert _RETIRED_CONTEXT_CALLS.isdisjoint(names)
    assert "agents" in modules
    assert {"workspace.list", "workspace.open", "agents.create"} <= names


def test_retired_context_operations_have_no_compatibility_alias() -> None:
    assert not hasattr(run_owned_operations, "ContextOperation")
