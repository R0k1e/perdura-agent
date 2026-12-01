"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.llm_wiki.config_provider import LLMWikiPluginConfigProvider
from perdura.plugins.builtin.llm_wiki.memory_driver import (
    MemoryDriver,
)
from perdura.plugins.builtin.llm_wiki.store import LLMWikiStore


def build_memory_driver(ctx: PluginRuntimeContext) -> MemoryDriver:
    del ctx
    return MemoryDriver()


def build_memory_provider(ctx: PluginRuntimeContext) -> LLMWikiStore:
    return LLMWikiStore(implementations=ctx.implementations)


def build_config_provider(ctx: PluginRuntimeContext) -> LLMWikiPluginConfigProvider:
    del ctx
    return LLMWikiPluginConfigProvider()
