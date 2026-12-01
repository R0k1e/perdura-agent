"""Behavior of the llm_wiki plugin's single Context memory surface."""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from pathlib import Path

import pytest
from helpers.builtin_plugins import load_builtin_plugin
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.memory_records import (
    MemoryContextSnapshot,
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.persistence.context.layout import context_memory_root
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import ContextId


class _OtherMemoryRuntime:
    """A differently named provider that must collide with the one surface."""

    @property
    def root(self) -> Path:
        return Path("/tmp/other-wiki")

    @property
    def name(self) -> str:
        return "other_wiki"

    @property
    def injection_rule(self) -> str:
        return "Reaches the Agent as the Context memory index."

    def is_available(self) -> bool:
        return True

    def with_plugin_configuration(self, values: Mapping[str, object]) -> MemoryRuntime:
        del values
        return self

    def bind_runtime(self, *, root: Path, context_id: ContextId) -> MemoryRuntime:
        del root, context_id
        return self

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def upsert(self, record: MemoryRecord) -> str:
        return record.path

    async def get(self, path: str) -> MemoryRecord:
        raise LookupError(path)

    async def delete(self, path: str) -> bool:
        del path
        return False

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> builtins.list[MemorySearchHit]:
        del query, filters, limit, offset
        return []

    async def build_context_snapshot(self) -> MemoryContextSnapshot:
        return MemoryContextSnapshot(prompt_text="", metadata={})


def _plugin_context(registry: PluginRegistry, *, plugin_name: str) -> PluginContext:
    return PluginContext(
        plugin_name=plugin_name,
        egress=host_configured_egress,
        registry=registry,
        driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
    )


def _registered_tool_names(registry: PluginRegistry) -> list[str]:
    return sorted(spec.qualified_name for spec in registry.iter_tool_specs())


def _register_llm_wiki(context: PluginContext) -> None:
    status = load_builtin_plugin(context, "llm-wiki")
    assert status.status is PluginLoadStatus.LOADED, status.error


def test_llm_wiki_registers_one_memory_provider_and_three_tools() -> None:
    registry = PluginRegistry()

    _register_llm_wiki(_plugin_context(registry, plugin_name="llm-wiki"))

    assert "llm-wiki" in registry.memory_providers
    assert {
        name for name in _registered_tool_names(registry) if name.startswith("wiki.")
    } == {"wiki.read", "wiki.search", "wiki.write"}


def test_no_module_level_tool_mutates_an_existing_concept() -> None:
    registry = PluginRegistry()
    _register_llm_wiki(_plugin_context(registry, plugin_name="llm-wiki"))

    memory_tools = [
        name for name in _registered_tool_names(registry) if name.startswith("wiki.")
    ]

    assert memory_tools == ["wiki.read", "wiki.search", "wiki.write"]


def test_registering_a_second_memory_surface_names_both_registrants() -> None:
    registry = PluginRegistry()
    _register_llm_wiki(_plugin_context(registry, plugin_name="llm-wiki"))

    with pytest.raises(ValueError) as error:
        registry.register_memory(_OtherMemoryRuntime(), owner="other_wiki")

    message = str(error.value)
    assert "llm-wiki" in message
    assert "other_wiki" in message
    assert "memory" in message
    assert sorted(registry.memory_providers) == ["llm-wiki"]


def test_memory_root_is_stable_and_context_owned(tmp_path: Path) -> None:
    first = context_memory_root(tmp_path, ContextId("research"))
    second = context_memory_root(tmp_path, ContextId("library"))

    assert first == context_memory_root(tmp_path, ContextId("research"))
    assert first != second
    assert first.parent.parent.parent == tmp_path / "contexts"
