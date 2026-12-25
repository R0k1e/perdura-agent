"""Native code calls and concurrent callers share real Context memory stores.

These component traversals use canonical admission and stored Contexts, real
source-grant authorization and llm-wiki providers. They do not start a Host.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.sandbox_policy import HostSecurity, RequestFlags
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_memory_access import NativeMemoryCaller
from perdura.app.context_runtime_queries import (
    ContextRuntimeMaterializer,
    ContextRuntimeQueries,
    ContextRuntimeView,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
)
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.plugin.manager import load_plugins
from perdura.infra.runtime.context_memory_access import LocalContextMemoryAccess
from perdura.infra.runtime.execution.memory_runtimes import (
    MemoryRuntimes,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
)
from perdura.kernel.context.models import (
    ContextRecord,
)
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import context_record
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    PluginName,
)

from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.config_service import build_test_secret_backend
from helpers.context_execution import (
    responsible_descriptor,
)
from helpers.instance_rows import with_views
from helpers.instance_state import build_empty_instance_state
from helpers.lived_context import LivedContext, open_lived_context

MEMORY_OWNER = ContextId("research")
MEMORY_OTHER = ContextId("planning")
MEMORY_SHARED = ContextId("preferences")


@dataclass(frozen=True)
class _MemoryCode:
    """The running code of one caller Context, and the call it makes."""

    configuration: ResolvedContext
    claim: CodeRunClaim
    call: NativeOperationRecord
    permission_goal_epoch: int


class MemorySnapshots:
    """Two workspaces and the personal Context that shares its memory with both."""

    def __init__(
        self,
        contexts: dict[ContextId, LivedContext],
        records: tuple[ContextRecord, ...],
    ) -> None:
        self.contexts = contexts
        self._code: dict[ContextId, _MemoryCode] = {}
        self.instance = with_views(
            build_empty_instance_state(),
            contexts=ContextDirectory(
                personal_context_id=MEMORY_SHARED,
                entries=tuple(_provisioned(record) for record in records),
            ),
        )

    async def start_code(self, context_id: ContextId, lineage: ContextLineage) -> None:
        """Code that no Inference sent starts and makes one call."""

        context = self.contexts[context_id]
        claim = await context.runs("memory-code")
        self._code[context_id] = _MemoryCode(
            configuration=resolve_context(lineage),
            claim=claim,
            call=await context.calls(claim, "shell.execute", {}),
            permission_goal_epoch=lineage.nodes[-1].permission_goal_epoch,
        )

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.contexts[context_id].read(question)

    async def now(self, context_id: ContextId) -> ContextNow:
        return await self.contexts[context_id].now(context_id)

    def now_at_once(self, context_id: ContextId) -> ContextNow:
        path = self.contexts[context_id].store.log.path
        return read_context_rows(path, context_id, context_now)

    def resident_state(self, context_id: ContextId) -> ContextNow:
        raise ContextRuntimeUnavailableError(context_id)

    def running_code(self, context_id: ContextId) -> CodeRunClaim:
        return self._code[context_id].claim

    def caller(self, context_id: ContextId) -> NativeMemoryCaller:
        """The running code of one caller Context, during its call."""

        code = self._code[context_id]
        return NativeMemoryCaller(
            context_id=context_id,
            configuration=code.configuration,
            permission_goal_epoch=code.permission_goal_epoch,
            security=RequestFlags(),
            inference=None,
            operation_id=code.call.operation_id,
            claim_id=code.claim.claim_id,
        )


def _provisioned(record: ContextRecord) -> ContextDirectoryEntry:
    return ContextDirectoryEntry(
        intent=ContextProvisioningIntent(
            context_id=record.context_id,
            parent_context_id=record.parent_context_id,
            layer=record.layer,
            operation_id=OperationId(f"create-{record.context_id}"),
            title=record.title,
            instructions=record.instructions,
            initial_responsible=responsible_descriptor(record.context_id),
            initial_declarations=record.declarations,
            parent_endpoint=None
            if record.parent_context_id is None
            else responsible_descriptor(record.parent_context_id),
        ),
        provisioning_message_id=MessageId(f"provision-{record.context_id}"),
        phase=ContextProvisioningPhase.READY,
        opened_message_id=record.opened_message_id,
    )


@asynccontextmanager
async def memory_contexts(registry: PluginRegistry) -> AsyncIterator[MemorySnapshots]:
    """The Contexts on their own stores, outside every folder a test compares."""

    bindings = tuple(
        PluginBinding(
            name=PluginName(item.manifest.name),
            version=item.manifest.version,
            content_digest=item.content_digest,
            binding_message_id=MessageId("memory-bound"),
        )
        for item in registry.list_plugin_packages()
    )
    async with AsyncExitStack() as stack:
        stores = Path(stack.enter_context(TemporaryDirectory()))
        contexts: dict[ContextId, LivedContext] = {}
        for context_id in (MEMORY_SHARED, MEMORY_OWNER, MEMORY_OTHER):
            shared = context_id == MEMORY_SHARED
            context = await open_lived_context(
                stores / f"{context_id}.db",
                *(bindings if shared else ()),
                context_id=context_id,
                parent=None if shared else MEMORY_SHARED,
                layer=AgentRole.PERSONAL if shared else AgentRole.WORKSPACE,
            )
            stack.push_async_callback(context.close)
            contexts[context_id] = context
        await contexts[MEMORY_SHARED].shares(
            *(
                ContextResourceGrant(
                    resource=SharedContextResource.MEMORY,
                    audience=ResourceAudience.CONTEXT,
                    grantee_context_id=owner,
                    export_id=None,
                    access=FileAccess.READ_WRITE,
                )
                for owner in (MEMORY_OWNER, MEMORY_OTHER)
            )
        )
        records = {
            context_id: await context.read(context_record)
            for context_id, context in contexts.items()
        }
        snapshots = MemorySnapshots(contexts, tuple(records.values()))
        for owner in (MEMORY_OWNER, MEMORY_OTHER):
            await snapshots.start_code(
                owner,
                ContextLineage(nodes=(records[MEMORY_SHARED], records[owner])),
            )
        yield snapshots


def memory_registry() -> PluginRegistry:
    registry = PluginRegistry()
    statuses = load_plugins(
        PluginContext(
            plugin_name="builtin",
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        ),
        tuple(
            package
            for package in builtin_plugin_package_snapshot()
            if str(package.manifest.name) == "llm-wiki"
        ),
    )
    assert statuses and all(
        status.status is PluginLoadStatus.LOADED for status in statuses
    )
    return registry


@dataclass
class MemoryHostSecurity:
    """The instance sandbox bound memory rechecks on the next effect."""

    current: HostSecurity = field(default_factory=HostSecurity)


def memory_runtimes(
    root: Path,
    registry: PluginRegistry,
    snapshots: MemorySnapshots,
    *,
    security: MemoryHostSecurity | None = None,
) -> tuple[MemoryRuntimes, ContextRuntimeQueries]:
    host_security = security if security is not None else MemoryHostSecurity()
    # Package installation is outside this component. The exact admitted package
    # pins still resolve to the real loaded registry and real provider.
    materializer = MagicMock(spec=ContextRuntimeMaterializer)
    view = MagicMock(spec=ContextRuntimeView)
    view.registry = registry
    materializer.runtime_for.return_value = view

    async def ensure(configuration: ResolvedContext) -> None:
        for selection in configuration.plugins:
            binding = selection.binding
            if binding is not None:
                package = registry.plugin_package(binding.name, binding.version)
                assert (
                    package is not None
                    and package.content_digest == binding.content_digest
                )

    materializer.ensure.side_effect = ensure
    coordinator = ContextAdmissionCoordinator()
    queries = ContextRuntimeQueries(
        snapshots,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=materializer,
        security=lambda: host_security.current,
    )
    directories = ContextDirectories(
        instance_root=root, directory=lambda: snapshots.instance.contexts
    )
    # The Host provisions workspace placement before binding a Run's provider.
    # Memory directories remain absent until an authorized provider operation.
    for entry in snapshots.instance.contexts.entries:
        if entry.phase is ContextProvisioningPhase.READY:
            directories.workspace(entry.intent.context_id).mkdir(
                parents=True, exist_ok=True
            )
    access = LocalContextMemoryAccess(
        snapshots, lambda: snapshots.instance, queries, coordinator, directories
    )
    memory = MemoryRuntimes(
        materializer=materializer,
        access=access,
        secret_backend=build_test_secret_backend(root),
        directories=directories,
        cleanup_timeout_seconds=5,
    )
    return memory, queries


@asynccontextmanager
async def bound_memory(
    root: Path, store: ContextId = MEMORY_OWNER
) -> AsyncIterator[
    tuple[MemoryRuntime, MemorySnapshots, ContextDirectories, MemoryHostSecurity]
]:
    registry = memory_registry()
    host_security = MemoryHostSecurity()
    async with memory_contexts(registry) as snapshots:
        manager, _queries = memory_runtimes(
            root, registry, snapshots, security=host_security
        )
        directories = ContextDirectories(
            instance_root=root, directory=lambda: snapshots.instance.contexts
        )
        async with manager:
            bound = await manager.native_binding(snapshots.caller(MEMORY_OWNER))
            if bound is None:
                raise RuntimeError("Memory provider did not bind")
            yield bound.runtimes[store], snapshots, directories, host_security
