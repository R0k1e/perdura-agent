"""Behavior tests for the registry's tool docs snapshot."""

from __future__ import annotations

from helpers.tool_surfaces import register_tool_classes
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.declarations import PluginModuleDocsDeclaration
from perdura.abi.tool.definition import Tool
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.specification import (
    ModuleTier,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
)
from perdura.app.plugin_host.registry import PluginRegistry


def _owned_tool_spec(name: str) -> ToolSpec:
    return ToolSpec(
        name=name,
        description="synthetic tool",
        tier=ToolTier.NAMED,
        signature=f"{name}()",
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )


def _registry_two_owners() -> PluginRegistry:
    registry = PluginRegistry()
    for module, owner in (("alpha", "plugin-a"), ("beta", "plugin-b")):
        spec = _owned_tool_spec("run")
        tool_type = type(f"Tool_{owner}", (Tool,), {"contract": spec})
        register_tool_classes(
            registry,
            module,
            tools=(tool_type,),
            module_docs=(
                PluginModuleDocsDeclaration(
                    module_name=module,
                    docs=ModuleDocs(prompt_summary=f"{module} summary"),
                    tier=ModuleTier.STANDARD,
                ),
            ),
            owner=owner,
        )
    return registry


def test_tool_docs_snapshot_excludes_owner_tools_and_module_docs() -> None:
    registry = _registry_two_owners()

    snapshot = registry.build_tool_docs_snapshot(
        excluded_plugins=frozenset({"plugin-a"})
    )

    assert {spec.owner for spec in snapshot.tool_specs} == {"plugin-b"}
    assert "beta" in snapshot.module_docs


def test_tool_docs_snapshot_without_exclusion_keeps_all() -> None:
    registry = _registry_two_owners()

    snapshot = registry.build_tool_docs_snapshot()

    assert {spec.owner for spec in snapshot.tool_specs} == {"plugin-a", "plugin-b"}
    assert {"alpha", "beta"} <= set(snapshot.module_docs)


def test_tool_docs_snapshot_keeps_module_topology_separate_from_visible_specs() -> None:
    registry = _registry_two_owners()
    visible = tuple(
        spec for spec in registry.iter_tool_specs() if spec.owner == "plugin-b"
    )

    snapshot = registry.build_tool_docs_snapshot(tool_specs=visible)

    assert {spec.qualified_name for spec in snapshot.tool_specs} == {"beta.run"}
    assert set(snapshot.module_nodes) == {"alpha", "beta"}
    assert set(type(snapshot.module_nodes["alpha"]).model_fields) == {
        "full_name",
        "tier",
        "parent_full_name",
        "member_top_level_tool_names",
        "shape_names",
    }
