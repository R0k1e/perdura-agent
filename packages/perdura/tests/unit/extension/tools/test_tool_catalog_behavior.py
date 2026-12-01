"""Behavior checks for the Agent-visible Tool catalog and handles."""

from __future__ import annotations

from collections.abc import Iterable

from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.tool.catalog import render_module_catalog, signature_with_inline_shapes
from perdura.abi.tool.specification import HandleSpec, ToolSpec, ToolTier
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.tool.docs import render_info


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    statuses = register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    assert statuses
    return registry


def _signature_lines(lines: Iterable[str]) -> tuple[str, ...]:
    """Every rendered line that is itself a callable signature, not prose.

    ``render_module_catalog`` emits an unindented signature line followed by
    indented description lines, so the original "not indented" filter found
    every module-owned signature. A bare top-level primitive with no
    ``doc_parent_module_name`` (``show``, CAT-004) renders only inside
    the index's own "Top-level tools:" list, where every line -- including
    the signature itself -- carries the list's own two-space indent; a
    signature is still recognized here by shape (it names the return type
    with ``->``) rather than by position.
    """
    return tuple(
        line.strip()
        for line in lines
        if line.strip() and "->" in line and not line.startswith("    ")
    )


def test_registered_tools_have_unique_public_contracts() -> None:
    registry = _registry()
    specs = registry.iter_tool_specs()

    names = tuple(spec.qualified_name for spec in specs)
    assert len(names) == len(set(names))
    assert all(spec.description and spec.signature for spec in specs)
    assert all(isinstance(spec.tier, ToolTier) for spec in specs)
    assert all(isinstance(spec, ToolSpec) for spec in specs)


def test_module_and_top_level_catalogs_expose_registered_signatures() -> None:
    registry = _registry()
    snapshot = registry.build_tool_docs_snapshot()
    registered = {spec.qualified_name: spec for spec in registry.iter_tool_specs()}
    rendered: set[str] = set(
        _signature_lines(render_info(tool_docs_snapshot=snapshot).splitlines())
    )
    for module in snapshot.module_docs:
        rendered.update(_signature_lines(render_module_catalog(snapshot, module)))

    assert rendered
    assert all(
        signature_with_inline_shapes(spec.signature, snapshot.shape_docs) in rendered
        for spec in registered.values()
    )


def test_handle_catalog_is_reachable_and_methods_are_typed() -> None:
    registry = _registry()
    handles = registry.list_handle_specs()

    assert handles
    assert all(isinstance(spec, HandleSpec) for spec in handles)
    assert all(spec.methods for spec in handles)
    # CAP-008: every Handle method is a `def`/`async def` declaration naming
    # itself, carrying no receiver -- a comparison against the implementation
    # replaces the old name-keyed exception for synchronous methods.
    assert all(
        method.signature.startswith(f"def {method.name}(")
        or method.signature.startswith(f"async def {method.name}(")
        for spec in handles
        for method in spec.methods
    )
