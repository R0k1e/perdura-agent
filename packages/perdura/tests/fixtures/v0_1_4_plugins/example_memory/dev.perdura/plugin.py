from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from perdura.abi.plugin.context import PluginContext, PluginRuntimeContext
from perdura.abi.plugin.declaration_document import PluginMemorySurfaceDocument
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.memory_records import (
    MemoryContextSnapshot,
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.primitive.identities import ContextId

_NAME = "example-external-memory"
_INJECTION_RULE = (
    "Reaches the Agent as the Job Memory Index or Instance Memory Index section "
    "of the Data Plane: the store's root index.md as the file is, followed by "
    "what the indexes miss. This example holds no concepts, so the section "
    "it contributes is always empty."
)


class ExampleExternalMemoryRuntime:
    """A memory runtime that holds nothing, to show the contract's shape.

    A concept is identified by its path -- where it sits within the one memory
    store this runtime is bound to, a Job's own or the instance's -- so every lookup, deletion and write here is keyed on that
    path and never on a store-assigned id.
    """

    def __init__(self, root: Path | None = None) -> None:
        self._root = root

    @property
    def root(self) -> Path | None:
        return self._root

    @property
    def name(self) -> str:
        return _NAME

    @property
    def injection_rule(self) -> str:
        return _INJECTION_RULE

    def is_available(self) -> bool:
        return True

    def with_plugin_configuration(
        self,
        values: Mapping[str, object],
    ) -> MemoryRuntime:
        del values
        return self

    def bind_runtime(self, *, root: Path, context_id: ContextId) -> MemoryRuntime:
        del context_id
        return ExampleExternalMemoryRuntime(root)

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def upsert(self, record: MemoryRecord) -> str:
        return record.path

    async def get(self, path: str) -> MemoryRecord:
        raise LookupError(f"example memory concept not found: {path}")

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
    ) -> list[MemorySearchHit]:
        del query, filters, limit, offset
        return []

    async def build_context_snapshot(self) -> MemoryContextSnapshot:
        return MemoryContextSnapshot(prompt_text="", metadata={"plugin": self.name})


def build_memory(ctx: PluginRuntimeContext) -> MemoryRuntime:
    del ctx
    return ExampleExternalMemoryRuntime()


def register(ctx: PluginContext) -> None:
    # Declares an external memory runtime provider. The host binds it to the
    # Job's one memory root and owns selection/lifecycle around that provider.
    ctx.declare_memory_surface(
        PluginMemorySurfaceDocument(
            factory=PluginCallableReference(
                module="dev.perdura/plugin.py", attribute="build_memory"
            ),
            name=_NAME,
            injection_rule=_INJECTION_RULE,
        )
    )
