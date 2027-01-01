"""Dashboard memory reads share the actual Context-owned provider lifetime."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
from helpers.authorized_memory_store import (
    AuthorizedMemoryStore,
    context_memory_resource,
)
from helpers.builtin_plugins import (
    builtin_implementations,
    builtin_plugin_package_snapshot,
)
from helpers.config_service import build_test_secret_backend
from helpers.long_context_reads import call_context
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import (
    MemoryAccessTarget,
    MemoryFilesystemPort,
    MemoryFilesystemResource,
)
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.memory_queries import MemoryQueries
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_memory_root,
)
from perdura.infra.runtime.context_memory_reads import LocalContextMemoryReads
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    PluginName,
    PluginVersion,
)

_OWNER = ContextId("personal")


@dataclass(frozen=True)
class _RuntimeView:
    registry: PluginRegistry


@dataclass(frozen=True)
class _Materializer:
    configuration: ResolvedContext
    view: _RuntimeView

    async def ensure(self, configuration: ResolvedContext) -> None:
        assert configuration == self.configuration

    def runtime_for(self, configuration: ResolvedContext) -> _RuntimeView:
        assert configuration == self.configuration
        return self.view


class _NoRunAccess:
    """This component binds a Context store without admitting a Run crossing."""

    def __init__(self, directories: ContextDirectories) -> None:
        self.directories = directories

    def bind_resource(self, target: ContextId, root: Path) -> MemoryFilesystemResource:
        return context_memory_resource(self.directories, target, root)

    async def prepare(
        self,
        run: RunRecord,
        target: ContextId,
        resource: MemoryFilesystemResource,
        access: FileAccess,
    ) -> MemoryAccessTarget:
        raise AssertionError("An operator snapshot does not prepare a Run effect")

    @asynccontextmanager
    async def hold(
        self,
        run: RunRecord,
        target: ContextId,
        access: FileAccess,
        *,
        prepared: MemoryAccessTarget,
        resource: MemoryFilesystemResource,
    ) -> AsyncIterator[MemoryFilesystemPort]:
        raise AssertionError("A snapshot read must not authorize a Run operation")
        yield

    async def authorize(
        self, run: RunRecord, target: ContextId, access: FileAccess
    ) -> ResolvedContext:
        raise AssertionError("A snapshot read must not authorize a Run operation")

    async def targets(self, run: RunRecord) -> tuple[ContextId, ...]:
        raise AssertionError("A snapshot read must not enumerate Run grants")


@dataclass(frozen=True)
class _Declared:
    """What the Context declares, as the Host reads it."""

    record: ContextRecord
    configuration: ResolvedContext

    async def now(self, call: BoundaryCallContext, context_id: ContextId) -> ContextNow:
        assert context_id == self.record.context_id
        return ContextNow(position=LogPosition(1), record=self.record)

    async def configuration_for(self, state: ContextNow) -> ResolvedContext:
        return self.configuration


def _queries(
    runtimes: MemoryRuntimes,
    record: ContextRecord,
    configuration: ResolvedContext,
    directories: ContextDirectories,
) -> MemoryQueries:
    declared = _Declared(record, configuration)
    return MemoryQueries(
        LocalContextMemoryReads(
            cast(LocalOperatorContextReads, declared),
            configurations=cast(ContextRuntimeQueries, declared),
            memory=runtimes,
            directories=directories,
        )
    )


@dataclass(frozen=True)
class _MemoryRead:
    context_id: ContextId
    runtimes: MemoryRuntimes
    configuration: ResolvedContext
    queries: MemoryQueries


@asynccontextmanager
async def _reading(
    root: Path,
    *,
    configured: bool = True,
    bind: bool = True,
    lifecycle: ContextLifecycle = ContextLifecycle.OPEN,
    seed: tuple[MemoryRecord, ...] = (),
) -> AsyncIterator[_MemoryRead]:
    package = next(
        item
        for item in builtin_plugin_package_snapshot()
        if item.manifest.name == "llm-wiki"
    )
    binding = PluginBinding(
        name=PluginName("llm-wiki"),
        version=PluginVersion(package.manifest.version),
        content_digest=package.content_digest,
        binding_message_id=MessageId("memory-binding"),
    )
    record = ContextRecord(
        context_id=_OWNER,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Personal memory",
        lifecycle=lifecycle,
        instructions="",
        opened_message_id=MessageId("memory-open"),
        declarations=ContextDeclarations(
            plugin_bindings=(binding,) if configured else ()
        ),
    )
    configuration = resolve_context(ContextLineage(nodes=(record,)))
    registry = PluginRegistry(
        memory_providers={
            "llm-wiki": AuthorizedMemoryStore(
                implementations=builtin_implementations("llm-wiki")
            )
        }
        if configured
        else {}
    )
    if configured:
        registry.record_plugin_package(
            PluginPackageRegistration(
                manifest=package.manifest,
                root=package.root,
                content=package.content,
                content_digest=package.content_digest,
                provided_surfaces=frozenset(),
            )
        )
    directories = ContextDirectories(instance_root=root, directory=ContextDirectory)
    directories.workspace(_OWNER).mkdir(parents=True, exist_ok=True)
    if seed:
        seed_store = AuthorizedMemoryStore(
            directories.memory(_OWNER),
            implementations=builtin_implementations("llm-wiki"),
        )
        for concept in seed:
            await seed_store.upsert(concept)
        await seed_store.shutdown()
    async with MemoryRuntimes(
        materializer=_Materializer(configuration, _RuntimeView(registry)),
        access=_NoRunAccess(directories),
        secret_backend=build_test_secret_backend(root),
        directories=directories,
        cleanup_timeout_seconds=1,
    ) as runtimes:
        if bind:
            await runtimes.ensure(configuration)
        yield _MemoryRead(
            _OWNER,
            runtimes,
            configuration,
            _queries(runtimes, record, configuration, directories),
        )


async def test_answers_the_contexts_own_bound_store(tmp_path: Path) -> None:
    record = MemoryRecord(
        path="notes.md",
        type="insight",
        title="Research notes",
        content="Evidence retained by the Context",
    )
    async with _reading(tmp_path, seed=(record,)) as reading:
        runtime = reading.runtimes.operator_runtime_for(
            reading.configuration, call_context().principal_id
        )
        assert runtime is not None
        expected = await runtime.build_context_snapshot()

        view = (
            await reading.queries.snapshot(call_context(), reading.context_id)
        ).unwrap()

        assert view.context_id == reading.context_id
        assert view.available is True
        assert view.memory_root == "memory"
        assert view.section is not None
        assert view.section.kind == "memory_index"
        assert view.section.body == expected.prompt_text
        assert expected.prompt_text
        assert runtime.root == context_memory_root(tmp_path, reading.context_id)


async def test_answers_available_with_no_section_when_the_store_is_empty(
    tmp_path: Path,
) -> None:
    async with _reading(tmp_path) as reading:
        view = (
            await reading.queries.snapshot(call_context(), reading.context_id)
        ).unwrap()

        assert view.available is True
        assert view.memory_root == "memory"
        assert view.section is None


async def test_bound_context_without_a_selected_provider_is_available_with_no_section(
    tmp_path: Path,
) -> None:
    async with _reading(tmp_path, configured=False) as reading:
        view = (
            await reading.queries.snapshot(call_context(), reading.context_id)
        ).unwrap()

        assert view.context_id == reading.context_id
        assert view.available is True
        assert view.memory_root == "memory"
        assert view.section is None


@pytest.mark.parametrize("lifecycle", [ContextLifecycle.OPEN, ContextLifecycle.CLOSED])
async def test_an_open_context_at_rest_shows_its_memory(
    tmp_path: Path, lifecycle: ContextLifecycle
) -> None:
    """It has done nothing since the Host started, so nothing opened its store."""

    record = MemoryRecord(
        path="kept.md", type="insight", title="Kept", content="Stored before the start"
    )
    async with _reading(
        tmp_path, bind=False, seed=(record,), lifecycle=lifecycle
    ) as reading:
        view = (
            await reading.queries.snapshot(call_context(), reading.context_id)
        ).unwrap()

    is_open = lifecycle is ContextLifecycle.OPEN
    assert (view.available, view.section is not None) == (is_open, is_open)


async def test_provider_is_not_resident_before_its_binding(tmp_path: Path) -> None:
    async with _reading(tmp_path, bind=False) as reading:
        assert (
            reading.runtimes.operator_runtime_for(
                reading.configuration, call_context().principal_id
            )
            is None
        )
        await reading.runtimes.ensure(reading.configuration)
        assert (
            reading.runtimes.operator_runtime_for(
                reading.configuration, call_context().principal_id
            )
            is not None
        )


async def test_release_removes_the_provider_view_but_preserves_the_store(
    tmp_path: Path,
) -> None:
    record = MemoryRecord(
        path="retained.md",
        type="insight",
        title="Retained",
        content="Stored evidence",
    )
    async with _reading(tmp_path, seed=(record,)) as reading:
        runtime = reading.runtimes.operator_runtime_for(
            reading.configuration, call_context().principal_id
        )
        assert runtime is not None
        await reading.runtimes.release_context(reading.context_id)

        assert (
            reading.runtimes.operator_runtime_for(
                reading.configuration, call_context().principal_id
            )
            is None
        )
        assert context_memory_root(tmp_path, reading.context_id).is_dir()
        await reading.runtimes.ensure(reading.configuration)
        rebound = reading.runtimes.operator_runtime_for(
            reading.configuration, call_context().principal_id
        )
        assert rebound is not None
        assert (await rebound.get(record.path)).content == record.content
