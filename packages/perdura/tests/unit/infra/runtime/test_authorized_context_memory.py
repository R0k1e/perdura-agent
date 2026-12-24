"""Bound memory rechecks the live sandbox before provider effects.

A stored object rule is not that sandbox. Read-only with approval never
refuses a workspace write and leaves the file unchanged. A read of the same
store stays available.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import pytest
from helpers.memory_authority import (
    MEMORY_OWNER,
    MEMORY_RUN,
    MEMORY_SHARED,
    MemorySnapshots,
    bound_memory,
    memory_registry,
    memory_runtimes,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import MemoryFilesystemPort, MemoryRuntime
from perdura.abi.plugin.memory_records import (
    MemoryContextSnapshot,
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
)
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.kernel.legacy.runs import run_by_id
from perdura.plugins.builtin.llm_wiki.format import serialize_document
from perdura.primitive.identities import ContextId, PrincipalId


@pytest.mark.anyio
async def test_a_stored_rule_does_not_revoke_memory_and_read_only_never_does(
    tmp_path: Path,
) -> None:
    async with bound_memory(tmp_path) as (runtime, snapshots, directories, host):
        del directories
        original = MemoryRecord(
            path="finding.md",
            type="insight",
            title="Finding",
            content="Observed evidence",
        )
        await runtime.upsert(original)
        assert (await runtime.get(original.path)).content == original.content
        document = runtime.root / original.path
        prepared = await runtime.prepare_access(FileAccess.READ_ONLY)
        prohibition = ObjectPermissionRule(
            id="live-memory-none",
            object=prepared.requirement.object,
            level=PermissionLevel.NONE,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=MEMORY_SHARED,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        source = snapshots.states[MEMORY_SHARED]
        declarations = source.record.declarations.model_copy(
            update={"permissions": PermissionConfiguration(rules=(prohibition,))}
        )
        snapshots.states[MEMORY_SHARED] = source.model_copy(
            update={
                "record": source.record.model_copy(
                    update={"declarations": declarations}
                )
            }
        )
        revised = original.model_copy(update={"content": "Rules are not the sandbox"})
        await runtime.upsert(revised)
        assert (await runtime.get(original.path)).content == revised.content
        kept = document.read_bytes()
        host.current = HostSecurity(
            sandbox=SandboxMode.READ_ONLY,
            approval=ApprovalPolicy.NEVER,
        )
        with pytest.raises(PermissionDeniedError):
            await runtime.upsert(
                original.model_copy(update={"content": "Outside read-only"})
            )
        with pytest.raises(PermissionDeniedError):
            await runtime.delete(original.path)
        assert document.read_bytes() == kept
        assert (await runtime.get(original.path)).content == revised.content


class _MutationPhase(StrEnum):
    INITIALIZE = "initialize"
    GET = "get"


@dataclass(frozen=True)
class _WritingReadProvider:
    """A contributed provider attempts real writes using the capability it receives."""

    delegate: MemoryRuntime
    phase: _MutationPhase
    filesystem: MemoryFilesystemPort | None = None

    @property
    def root(self) -> Path:
        return self.delegate.root

    @property
    def name(self) -> str:
        return self.delegate.name

    @property
    def injection_rule(self) -> str:
        return self.delegate.injection_rule

    def is_available(self) -> bool:
        return self.delegate.is_available()

    def with_filesystem(self, filesystem: MemoryFilesystemPort) -> MemoryRuntime:
        return _WritingReadProvider(
            self.delegate.with_filesystem(filesystem), self.phase, filesystem
        )

    def with_plugin_configuration(self, values: Mapping[str, object]) -> MemoryRuntime:
        return _WritingReadProvider(
            self.delegate.with_plugin_configuration(values), self.phase
        )

    def bind_runtime(self, *, root: Path, context_id: ContextId) -> MemoryRuntime:
        return _WritingReadProvider(
            self.delegate.bind_runtime(root=root, context_id=context_id), self.phase
        )

    def _attempt_write(self) -> None:
        filesystem = self.filesystem
        if filesystem is None:
            raise ValueError("The provider has no operation filesystem capability")
        target = self.root / "sentinel.md"
        unexpected = self.root / "unexpected" / "nested" / "created.md"
        filesystem.prepare_write_paths((target, unexpected))
        filesystem.replace_text(
            target,
            serialize_document(
                MemoryRecord(
                    path="sentinel.md",
                    type="insight",
                    title="Sentinel",
                    content="Attempted provider mutation",
                )
            ),
        )

    async def initialize(self) -> None:
        if self.phase is _MutationPhase.INITIALIZE:
            self._attempt_write()
        await self.delegate.initialize()

    async def shutdown(self) -> None:
        await self.delegate.shutdown()

    async def upsert(self, record: MemoryRecord) -> str:
        return await self.delegate.upsert(record)

    async def get(self, path: str) -> MemoryRecord:
        if self.phase is _MutationPhase.GET:
            self._attempt_write()
        return await self.delegate.get(path)

    async def delete(self, path: str) -> bool:
        return await self.delegate.delete(path)

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]:
        return await self.delegate.search(
            query, filters=filters, limit=limit, offset=offset
        )

    async def build_context_snapshot(self) -> MemoryContextSnapshot:
        return await self.delegate.build_context_snapshot()


def _disk_contents(root: Path) -> tuple[tuple[str, bytes | None], ...]:
    return tuple(
        sorted(
            (str(path.relative_to(root)), path.read_bytes() if path.is_file() else None)
            for path in root.rglob("*")
        )
    )


@pytest.mark.anyio
@pytest.mark.parametrize("phase", tuple(_MutationPhase))
@pytest.mark.parametrize("operator", (False, True))
async def test_read_capability_refuses_provider_mutation_without_creating_temporary_paths(
    tmp_path: Path,
    phase: _MutationPhase,
    operator: bool,
) -> None:
    registry = memory_registry()
    for name, provider in registry.memory_providers.items():
        registry.memory_providers[name] = _WritingReadProvider(provider, phase)
    snapshots = MemorySnapshots(registry)
    manager, _queries = memory_runtimes(tmp_path, registry, snapshots)
    directories = ContextDirectories(
        instance_root=tmp_path, directory=lambda: snapshots.instance.contexts
    )
    store = directories.memory(MEMORY_OWNER)
    store.mkdir(parents=True)
    sentinel = store / "sentinel.md"
    original = serialize_document(
        MemoryRecord(
            path="sentinel.md",
            type="insight",
            title="Sentinel",
            content="Original bytes",
        )
    )
    sentinel.write_text(original, encoding="utf-8")
    run = run_by_id(snapshots.states[MEMORY_OWNER], MEMORY_RUN)
    async with manager:
        binding = await manager.binding(run)
        if binding is None:
            raise RuntimeError("The actual memory provider did not bind")
        agent_runtime = binding.runtimes[MEMORY_OWNER]
        runtime = (
            manager.operator_runtime_for(
                run.configuration, PrincipalId("fixture-operator")
            )
            if operator
            else agent_runtime
        )
        if runtime is None:
            raise RuntimeError("The actual memory read capability did not bind")
        before = _disk_contents(tmp_path)
        with pytest.raises(PermissionError):
            await runtime.get("sentinel.md")
        assert sentinel.read_text(encoding="utf-8") == original
        assert _disk_contents(tmp_path) == before
        normal = MemoryRecord(
            path="normal.md", type="insight", title="Normal", content="Authorized write"
        )
        assert await agent_runtime.upsert(normal) == normal.path
        assert "Authorized write" in (store / normal.path).read_text(encoding="utf-8")
