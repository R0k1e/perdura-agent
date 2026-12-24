"""Real Host filesystem authority for memory format and ranking component tests.

Each call acquires a fresh held filesystem operation, so edits between calls
are observed without carrying a source ticket across the external mutation.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.implementation import PluginImplementationResolver
from perdura.abi.plugin.memory_provider import (
    MemoryAccessTarget,
    MemoryFileStatus,
    MemoryFilesystemPort,
    MemoryRuntime,
)
from perdura.abi.plugin.memory_records import (
    MemoryContextSnapshot,
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
)
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.infra.runtime.execution.memory_filesystem import (
    HostMemoryResource,
    MemoryDirectoryMembershipCache,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.llm_wiki.models import WikiFieldWeights
from perdura.plugins.builtin.llm_wiki.store import LLMWikiStore, MemoryDiagnostic
from perdura.primitive.identities import ContextId

_OWNER = ContextId("memory-component")


def observe_memory_read(path: Path) -> None:
    """An observation seam for filesystem work budgets, without changing I/O."""


class _Authority:
    def __init__(self, policy: CurrentFilePolicy, access: FileAccess) -> None:
        self.policy = policy
        self.access = access
        self.active = True

    def authorize(
        self,
        requirement: PermissionRequirement,
        aliases: tuple[FilesystemPermissionObject, ...],
    ) -> None:
        if not self.active:
            raise PermissionError("The component filesystem capability has ended")
        if (
            self.access is FileAccess.READ_ONLY
            and requirement.level is PermissionLevel.READ_WRITE
        ):
            raise PermissionError("A read capability cannot mutate the component store")
        decision = self.policy.resolve(
            (requirement,), refusal_aliases=((requirement, aliases),)
        )
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionUnavailableError(decision.missing)


class _ObservedFilesystem:
    def __init__(self, filesystem: MemoryFilesystemPort) -> None:
        self.filesystem = filesystem

    def close(self) -> None:
        self.filesystem.close()

    def prepare_write_paths(self, paths: tuple[Path, ...]) -> None:
        self.filesystem.prepare_write_paths(paths)

    def read_text(self, path: Path) -> str:
        observe_memory_read(path)
        return self.filesystem.read_text(path)

    def status(self, path: Path, *, follow_symlinks: bool = True) -> MemoryFileStatus:
        return self.filesystem.status(path, follow_symlinks=follow_symlinks)

    def list_directory(self, path: Path) -> tuple[str, ...]:
        return self.filesystem.list_directory(path)

    def ensure_directory(self, path: Path) -> None:
        self.filesystem.ensure_directory(path)

    def replace_text(self, path: Path, text: str) -> None:
        self.filesystem.replace_text(path, text)

    def unlink(self, path: Path) -> bool:
        return self.filesystem.unlink(path)


class AuthorizedMemoryStore:
    """Exercise the actual provider inside its explicitly provisioned workspace."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        implementations: PluginImplementationResolver,
        context_id: ContextId | None = None,
        field_weights: WikiFieldWeights | None = None,
    ) -> None:
        self._store = (
            LLMWikiStore(root, implementations=implementations, context_id=context_id)
            if field_weights is None
            else LLMWikiStore(
                root,
                implementations=implementations,
                context_id=context_id,
                field_weights=field_weights,
            )
        )
        self._owner = context_id or _OWNER
        self._membership_cache = MemoryDirectoryMembershipCache()

    @classmethod
    def _bound(cls, store: LLMWikiStore, owner: ContextId) -> AuthorizedMemoryStore:
        result = object.__new__(cls)
        result._store = store
        result._owner = owner
        result._membership_cache = MemoryDirectoryMembershipCache()
        return result

    @property
    def root(self) -> Path:
        return self._store.root

    @property
    def name(self) -> str:
        return self._store.name

    @property
    def injection_rule(self) -> str:
        return self._store.injection_rule

    def is_available(self) -> bool:
        return self._store.is_available()

    def with_filesystem(self, filesystem: MemoryFilesystemPort) -> MemoryRuntime:
        # A real MemoryRuntimes binding supplies its own authority; the fixture
        # never substitutes its workspace scope for that admitted capability.
        return self._store.with_filesystem(filesystem)

    def bind_runtime(
        self, *, root: Path, context_id: ContextId
    ) -> AuthorizedMemoryStore:
        return self._bound(
            self._store.bind_runtime(root=root, context_id=context_id), context_id
        )

    def with_plugin_configuration(
        self, values: Mapping[str, object]
    ) -> AuthorizedMemoryStore:
        return self._bound(self._store.with_plugin_configuration(values), self._owner)

    @contextmanager
    def _resource(
        self, access: FileAccess
    ) -> Iterator[tuple[HostMemoryResource, _Authority]]:
        root = self.root
        # This is synthetic workspace provisioning, separate from provider I/O.
        root.parent.mkdir(parents=True, exist_ok=True)
        workspace = root.parent.resolve()
        sources = FilesystemSourceRegistry(
            instance_id=LOCAL_INSTANCE_ID,
            bindings=(
                source_binding(
                    LOCAL_INSTANCE_ID,
                    Path("/"),
                    FilesystemNamespace.HOST,
                    None,
                    resolve=Path.resolve,
                ),
                source_binding(
                    LOCAL_INSTANCE_ID,
                    workspace,
                    FilesystemNamespace.HOST,
                    None,
                    resolve=Path.resolve,
                ),
            ),
        )
        record = ContextRecord(
            context_id=self._owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Exercise the component memory store",
        )
        policy = CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=self._owner,
            goal_epoch=record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(record,)),
            agent_root=workspace,
            workspace_root=workspace,
        )
        authority = _Authority(policy, access)
        resource = HostMemoryResource(
            root=root,
            owner=self._owner,
            sources=sources,
            instance_root=workspace / "_instance_control",
            membership_cache=self._membership_cache,
            ownership_object=sources.object_at(
                workspace / root.name, extent=FilesystemObjectExtent.DIRECTORY
            ),
        )
        try:
            yield resource, authority
        finally:
            authority.active = False
            resource.close()

    @contextmanager
    def _operation(self, access: FileAccess) -> Iterator[LLMWikiStore]:
        with self._resource(access) as (resource, authority):
            prepared = resource.prepare_access(access, 0)
            authority.authorize(prepared.requirement, prepared.refusal_aliases)
            for requirement in prepared.additional_requirements:
                authority.authorize(requirement, ())
            filesystem = _ObservedFilesystem(resource.filesystem(authority))
            try:
                yield self._store.with_filesystem(filesystem)
            finally:
                filesystem.close()

    async def prepare_access(self, access: FileAccess) -> MemoryAccessTarget:
        with self._resource(access) as (resource, _authority):
            return resource.prepare_access(access, 0)

    @contextmanager
    def _held_access(
        self, access: FileAccess, prepared: MemoryAccessTarget
    ) -> Iterator[None]:
        with self._resource(access) as (resource, authority):
            actual = resource.prepare_access(access, 0)
            if actual != prepared:
                raise PermissionError("The prepared component resource changed")
            authority.authorize(actual.requirement, actual.refusal_aliases)
            for requirement in actual.additional_requirements:
                authority.authorize(requirement, ())
            filesystem = resource.filesystem(authority)
            try:
                yield
            finally:
                filesystem.close()

    @asynccontextmanager
    async def hold_access(
        self, access: FileAccess, prepared: MemoryAccessTarget
    ) -> AsyncIterator[None]:
        with self._held_access(access, prepared):
            yield

    async def read_evidence(self, path: str) -> str:
        with self._resource(FileAccess.READ_ONLY) as (resource, authority):
            filesystem = _ObservedFilesystem(resource.filesystem(authority))
            try:
                return filesystem.read_text(self.root / path)
            finally:
                filesystem.close()

    async def initialize(self) -> None:
        with self._operation(FileAccess.READ_ONLY) as store:
            await store.initialize()

    async def shutdown(self) -> None:
        await self._store.shutdown()

    async def upsert(self, record: MemoryRecord) -> str:
        with self._operation(FileAccess.READ_WRITE) as store:
            return await store.upsert(record)

    async def get(self, path: str) -> MemoryRecord:
        with self._operation(FileAccess.READ_ONLY) as store:
            return await store.get(path)

    async def delete(self, path: str) -> bool:
        with self._operation(FileAccess.READ_WRITE) as store:
            return await store.delete(path)

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]:
        with self._operation(FileAccess.READ_ONLY) as store:
            return await store.search(
                query, filters=filters, limit=limit, offset=offset
            )

    async def build_context_snapshot(self) -> MemoryContextSnapshot:
        with self._operation(FileAccess.READ_ONLY) as store:
            return await store.build_context_snapshot()

    def indexed_records(self) -> list[MemoryRecord]:
        with self._operation(FileAccess.READ_ONLY) as store:
            return store.indexed_records()

    def diagnostics(self) -> tuple[MemoryDiagnostic, ...]:
        with self._operation(FileAccess.READ_ONLY) as store:
            return store.diagnostics()

    def shown_root_index_grant(self) -> tuple[str, str] | None:
        return self._store.shown_root_index_grant()

    def mutated_index_names(self) -> tuple[str, ...]:
        return self._store.mutated_index_names()


def context_memory_resource(
    directories: ContextDirectories, owner: ContextId, root: Path
) -> HostMemoryResource:
    """Construct a real temporary Context directory source, with no permission answer."""
    if root != directories.memory(owner):
        raise ValueError("The component source must use its actual directory builder")
    roots = directories.roots(owner)
    placement = source_binding(
        LOCAL_INSTANCE_ID,
        roots.workspace,
        roots.workspace_namespace,
        roots.workspace_owner_context_id,
        logical_root="/workspace"
        if roots.workspace_namespace is FilesystemNamespace.TASK
        else None,
        resolve=Path.resolve,
    )
    sources = FilesystemSourceRegistry(
        instance_id=LOCAL_INSTANCE_ID,
        bindings=(
            source_binding(
                LOCAL_INSTANCE_ID,
                Path("/"),
                FilesystemNamespace.HOST,
                None,
                resolve=Path.resolve,
            ),
            placement,
        ),
    )
    return HostMemoryResource(
        root=root,
        owner=owner,
        sources=sources,
        instance_root=directories.instance_root,
        ownership_object=sources.object_at(
            placement.native_root / root.relative_to(roots.workspace),
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
    )
