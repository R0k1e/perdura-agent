from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.plugin.declaration_document import PluginToolSurfaceDocument
from perdura.abi.plugin.declarations import PluginModuleDocsDeclaration
from perdura.abi.tool.catalog import project_callable_capabilities
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.specification import ModuleTier
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress


def _builtin_registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry


def test_context_catalog_exposes_context_readers_and_agent_creation() -> None:
    registry = _builtin_registry()
    snapshot = registry.build_tool_docs_snapshot()

    assert {
        spec.qualified_name for spec in snapshot.tool_specs if spec.module == "agents"
    } == {"agents.create"}
    assert {
        spec.qualified_name
        for spec in snapshot.tool_specs
        if spec.module == "workspace"
    } == {"workspace.open", "workspace.list"}


_FETCH_CALLABLE_DELETED = "web.fetch"
"""The GET extractor that used to share the web module.

Named here because its absence is the contract: Agent HTTP is web.request,
and a rendered surface that still names web.fetch has restored the deleted
callable.
"""


def test_web_catalog_exposes_each_callable_and_its_result_handle() -> None:
    registry = _builtin_registry()
    snapshot = registry.build_tool_docs_snapshot()
    names = {spec.qualified_name for spec in snapshot.tool_specs}
    handles = {handle.contract.handle_type for handle in registry.iter_handle_classes()}

    assert {"web.search", "web.request", "web.download"} <= names
    assert {"WebSearchHandle", "WebRequestHandle", "WebDownloadHandle"} <= handles
    assert _FETCH_CALLABLE_DELETED not in names


def test_first_hop_info_contract_and_skill_summary_expose_discovery_boundaries() -> (
    None
):
    registry = _builtin_registry()
    capabilities = project_callable_capabilities(registry.build_tool_docs_snapshot())
    capability_names = {item.name for item in capabilities}
    assert "skill" in capability_names
    assert "workspace.plugins" in capability_names
    assert "mcp" in capability_names
    assert "man" in capability_names


def test_context_registers_under_explicit_runtime_parent() -> None:
    snapshot = _builtin_registry().build_tool_docs_snapshot()

    assert snapshot.module_nodes["agents"].parent_full_name == ""
    assert "agents" in snapshot.module_docs


def test_work_docs_register_as_a_root_module() -> None:
    snapshot = _builtin_registry().build_tool_docs_snapshot()

    assert snapshot.module_nodes["work"].parent_full_name == ""
    assert "work" in snapshot.module_docs
    assert not any(name.startswith("task.work") for name in snapshot.module_nodes)


def test_events_source_families_register_under_explicit_events_parent() -> None:
    snapshot = _builtin_registry().build_tool_docs_snapshot()

    assert (
        snapshot.module_nodes["events.source.timer"].parent_full_name == "events.source"
    )
    assert (
        snapshot.module_nodes["events.source.file"].parent_full_name == "events.source"
    )
    assert snapshot.module_nodes["events.source"].parent_full_name == "events"
    assert snapshot.module_nodes["events.webhook"].parent_full_name == "events"
    assert tuple(
        sorted(
            node.full_name
            for node in snapshot.module_nodes.values()
            if node.parent_full_name == "events"
        )
    ) == (
        "events.source",
        "events.webhook",
    )


def test_dotted_module_registration_requires_explicit_direct_parent() -> None:
    registry = PluginRegistry()

    with pytest.raises(ValueError, match="explicit direct parent"):
        registry.register_tool_surface(
            PluginToolSurfaceDocument(
                module_docs=(
                    PluginModuleDocsDeclaration(
                        module_name="task.child",
                        docs=ModuleDocs(prompt_summary="x", info_doc="y"),
                        tier=ModuleTier.STANDARD,
                    ),
                )
            ),
            owner="builtin",
        )
