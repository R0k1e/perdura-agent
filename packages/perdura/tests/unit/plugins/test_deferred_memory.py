"""Context Memory metadata remains data until the first real operation."""

from collections.abc import Mapping
from pathlib import Path
from threading import Event, get_ident

import anyio
import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.memory_authority import (
    MEMORY_OWNER,
    memory_contexts,
    memory_runtimes,
)
from helpers.plugin_runtime_context import bare_runtime_context
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.declaration_document import PluginMemorySurfaceDocument
from perdura.abi.plugin.memory_provider import (
    MemoryFileEvidence,
    MemoryFilesystemPort,
    MemoryRuntime,
)
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.app.plugin_host.deferred_bindings import DeferredMemory, DeferredRuntime
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.infra.plugin.manager import PluginPackage
from perdura.primitive.identities import (
    ContextId,
    PluginName,
)


def _memory_package() -> PluginPackage:
    return next(
        item
        for item in builtin_plugin_package_snapshot()
        if item.manifest.name == "llm-wiki"
    )


class _Memory:
    name = "llm-wiki"
    injection_rule = "Read memory when needed."

    def __init__(
        self,
        events: list[tuple[str, object]],
        *,
        values: Mapping[str, object] | None = None,
        root: Path = Path("/"),
    ):
        self.events = events
        self.values = values or {}
        self.root = root
        self.evidence = {"shown": False, "mutated": False}

    def is_available(self):
        return True

    def with_filesystem(self, filesystem: MemoryFilesystemPort):
        result = _Memory(self.events, values=self.values, root=self.root)
        result.filesystem = filesystem
        result.evidence = self.evidence
        return result

    def with_plugin_configuration(self, values):
        self.events.append(("configure", dict(values)))
        return _Memory(self.events, values=dict(values), root=self.root)

    def bind_runtime(self, *, root, context_id):
        self.events.append(("bind", context_id))
        return _Memory(self.events, values=self.values, root=root)

    async def initialize(self):
        self.events.append(("initialize", self.root))
        if hasattr(self, "filesystem"):
            self.filesystem.read_text(self.root / "index.md")
            self.evidence["shown"] = True

    async def shutdown(self):
        self.events.append(("shutdown", self.root))

    async def get(self, path):
        return MemoryRecord(
            path=path,
            type="insight",
            title="Value",
            content=str(self.values.get("value", "default")),
        )

    async def upsert(self, record):
        target = self.root / "index.md"
        self.filesystem.prepare_write_paths((target,))
        self.filesystem.replace_text(target, record.content)
        self.evidence["mutated"] = True
        return record.path

    async def delete(self, path):
        return False

    async def search(self, query, *, filters=None, limit=10, offset=0):
        return []

    async def build_context_snapshot(self):
        raise AssertionError("This regression reads individual memory records")

    def shown_root_index_grant(self):
        return (str(self.root), "index.md") if self.evidence["shown"] else None

    def mutated_index_names(self):
        return ("index.md",) if self.evidence["mutated"] else ()


def _deferred(
    events: list[tuple[str, object]],
    *,
    gate: tuple[Event, Event] | None = None,
    loop_thread: int | None = None,
) -> DeferredMemory:
    package = _memory_package()
    reference = PluginCallableReference(module="memory", attribute="factory")

    def resolve(package, binding):
        events.append(("resolve", get_ident()))
        if gate is not None:
            entered, release = gate
            entered.set()
            assert get_ident() != loop_thread, (
                "Memory module resolution blocked the Host loop"
            )
            if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("Memory first use did not release its module gate")
        return lambda context: _Memory(events)

    modules = PluginModulePackage(
        name=PluginName(package.manifest.name),
        content_digest=package.content_digest,
        root=package.root,
    )
    return DeferredMemory(
        PluginMemorySurfaceDocument(
            factory=reference,
            name=str(package.manifest.name),
            injection_rule="Read memory when needed.",
        ),
        DeferredRuntime(
            modules,
            reference,
            bare_runtime_context(modules),
            MemoryRuntime,
            resolve,
        ),
    )


async def test_configuration_and_binding_preserve_lazy_isolated_memory(
    tmp_path: Path,
) -> None:
    events: list[tuple[str, object]] = []
    memory = _deferred(events)
    with pytest.raises(ValueError, match="Context root binding"):
        _ = memory.root
    await memory.shutdown()
    assert events == []
    values = {"value": "first"}
    first = memory.with_plugin_configuration(values).bind_runtime(
        root=tmp_path / "first", context_id=ContextId("first")
    )
    second = memory.with_plugin_configuration({"value": "second"}).bind_runtime(
        root=tmp_path / "second", context_id=ContextId("second")
    )
    values["value"] = "changed"
    assert first.root == tmp_path / "first"
    assert second.root == tmp_path / "second"
    assert events == []
    await first.initialize()
    await second.initialize()
    assert (await first.get("value.md")).content == "first"
    assert (await second.get("value.md")).content == "second"
    assert len([event for event in events if event[0] == "resolve"]) == 1


async def test_context_memory_ensure_loads_only_on_first_operation(
    tmp_path: Path,
) -> None:
    events: list[tuple[str, object]] = []
    entered, release = Event(), Event()
    loop_thread = get_ident()
    memory = _deferred(events, gate=(entered, release), loop_thread=loop_thread)
    package = _memory_package()
    registry = PluginRegistry(memory_providers={memory.name: memory})
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=package.manifest,
            root=package.root,
            content=package.content,
            content_digest=package.content_digest,
            provided_surfaces=frozenset(),
        )
    )
    async with memory_contexts(registry) as snapshots:
        run = snapshots.caller(MEMORY_OWNER)
        runtimes, _queries = memory_runtimes(tmp_path, registry, snapshots)
        directories = ContextDirectories(
            instance_root=tmp_path, directory=lambda: snapshots.instance.contexts
        )
        root = directories.memory(MEMORY_OWNER)
        root.mkdir(parents=True)
        (root / "index.md").write_text("Original index")
        async with runtimes:
            await runtimes.ensure(run.configuration)
            assert events == []
            binding = await runtimes.native_binding(run)
            assert binding is not None
            runtime = binding.runtimes[MEMORY_OWNER]
            assert runtime is not None
            assert runtime.name == package.manifest.name
            assert isinstance(runtime, MemoryFileEvidence)
            assert runtime.shown_root_index_grant() is None
            assert runtime.mutated_index_names() == ()
            assert events == []

            async def observe_loop() -> None:
                try:
                    assert await anyio.to_thread.run_sync(
                        entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )
                finally:
                    release.set()

            async with anyio.create_task_group() as group:
                group.start_soon(observe_loop)
                for _ in range(8):
                    group.start_soon(runtime.get, "value.md")
            assert len([event for event in events if event[0] == "resolve"]) == 1
            assert (
                next(event[1] for event in events if event[0] == "resolve")
                != loop_thread
            )
            assert len([event for event in events if event[0] == "initialize"]) == 1
            assert runtime.shown_root_index_grant() == (str(runtime.root), "index.md")
            assert runtime.mutated_index_names() == ()
            await runtime.upsert(
                MemoryRecord(
                    path="value.md",
                    type="insight",
                    title="Value",
                    content="Updated index",
                )
            )
            assert (root / "index.md").read_text() == "Updated index"
            assert runtime.mutated_index_names() == ("index.md",)
