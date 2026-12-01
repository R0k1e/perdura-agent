"""Memory tools carry visible signatures without activating llm-wiki."""

from __future__ import annotations

from helpers.builtin_plugins import load_builtin_plugin
from perdura.abi.tool.catalog import project_callable_capabilities
from perdura.abi.tool.specification import ToolTier
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher

_MEMORY_TOOLS = ("wiki.write", "wiki.search", "wiki.read")


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    load_builtin_plugin(
        PluginContext(
            plugin_name="llm-wiki",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        ),
        "llm-wiki",
    )
    return registry


def test_memory_tools_declare_signed_signatures() -> None:
    specs = {spec.qualified_name: spec for spec in _registry().iter_tool_specs()}

    for name in _MEMORY_TOOLS:
        spec = specs[name]
        assert spec.tier is ToolTier.SIGNED, name
        assert spec.signature
        assert "(" in spec.signature


def test_capability_projection_shows_memory_signatures_without_skill_activation() -> (
    None
):
    snapshot = _registry().build_tool_docs_snapshot()
    capabilities = {item.name: item for item in project_callable_capabilities(snapshot)}
    memory = capabilities["wiki"]
    members = {member.name: member for member in memory.members}

    for name in ("write", "search", "read"):
        member = members[name]
        assert member.signature is not None, name
        assert member.signature.startswith("await wiki.")
        assert "(" in member.signature
