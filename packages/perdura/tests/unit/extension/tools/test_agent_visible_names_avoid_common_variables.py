"""Catalog membership of the three Agent-visible names that left common variables.

Agent-visible names avoid common variables: the IM module, the documentation
primitive and the memory module were bound as `im`, `info` and `memory`, names
an Agent's own code binds for an image, a mapping and a model state. Their
visible spellings are now `comms`, `man` and `wiki`. The assertions read the
effective Tool catalog built from the registered builtin plugins, so they hold
for the registered surface and not for any prose that describes it.
"""

from __future__ import annotations

from helpers.builtin_plugins import register_standard_plugins
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress

_RENAMED = {"im": "comms", "info": "man", "memory": "wiki"}


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry


def _root_names(registry: PluginRegistry) -> set[str]:
    """Every first segment an Agent can bind from the registered Tool catalog."""

    return {spec.qualified_name.split(".", 1)[0] for spec in registry.iter_tool_specs()}


def test_the_catalog_binds_the_new_names_and_none_of_the_old() -> None:
    roots = _root_names(_registry())

    assert {"comms", "man", "wiki"} <= roots
    assert roots.isdisjoint({"im", "info", "memory"})


def test_the_im_submodules_hang_under_comms() -> None:
    qualified = {spec.qualified_name for spec in _registry().iter_tool_specs()}

    for provider in ("email", "feishu", "telegram", "weixin"):
        assert f"comms.{provider}.setup.begin" in qualified
        assert f"im.{provider}.setup.begin" not in qualified
    assert "comms.list_configured" in qualified


def test_the_memory_tools_are_wiki_tools() -> None:
    qualified = {spec.qualified_name for spec in _registry().iter_tool_specs()}

    assert {"wiki.write", "wiki.search", "wiki.read"} <= qualified
    assert qualified.isdisjoint({"memory.write", "memory.search", "memory.read"})


def test_the_documentation_primitive_is_man() -> None:
    registry = _registry()
    bare = {
        spec.qualified_name
        for spec in registry.iter_tool_specs()
        if "." not in spec.qualified_name
    }

    assert "man" in bare
