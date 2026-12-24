"""Native code calls and concurrent callers share real Context memory stores.

These component traversals use canonical admission and command reducers, real
source-grant authorization and llm-wiki providers. They do not start a Host.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock

from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.sandbox_policy import HostSecurity, RequestFlags
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.abi.plugin.events import SubscriptionId
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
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
from perdura.infra.plugin.manager import load_plugins
from perdura.infra.runtime.context_memory_access import LocalContextMemoryAccess
from perdura.infra.runtime.execution.memory_runtimes import (
    MemoryRuntimes,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunSubmission,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextRecord,
)
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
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
    OccurredAt,
    OperationId,
    PluginName,
)

from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.config_service import build_test_secret_backend
from helpers.context_execution import (
    bind_responsible,
    responsible_descriptor,
)
from helpers.instance_rows import with_views
from helpers.instance_state import build_empty_instance_state
from helpers.python_values import encoded_python_value

MEMORY_OWNER = ContextId("research")
MEMORY_OTHER = ContextId("planning")
MEMORY_SHARED = ContextId("preferences")
# The running code of each caller Context, and the call it makes.
MEMORY_CODE_RUN = CodeRunId("memory-code")
MEMORY_CLAIM = MessageId("memory-claim")
MEMORY_CALL = OperationId("memory-call")


def running_memory_state(record: ContextRecord) -> ContextState:
    """A Context whose running code, started by an Event, made one call."""

    state = bind_responsible(ContextState(record=record))
    context_id = record.context_id
    call = NativeOperationRecord(
        host_handle_source_operation_id=None,
        context_id=context_id,
        run_id=None,
        operation_id=MEMORY_CALL,
        origin=CodeRunOperationOrigin(claim_message_id=MEMORY_CLAIM),
        request=SyscallRequest(
            name=SyscallName("shell.execute"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("memory-call:requested"),
        requested_at=OccurredAt(3),
        phase=OperationPhase.EXECUTING,
        deadline_at=None,
    )
    return state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={
                    "pending": (
                        CodeRunSubmission(
                            code_run_id=MEMORY_CODE_RUN,
                            context_id=context_id,
                            canonical_code="pass",
                            inputs=CodeRuntimePreparation(
                                args=encoded_python_value({})
                            ),
                            subscription_id=SubscriptionId("memory-event"),
                        ),
                    ),
                    "running": (
                        CodeRunClaim(
                            code_run_id=MEMORY_CODE_RUN,
                            context_id=context_id,
                            claim_id=MEMORY_CLAIM,
                        ),
                    ),
                }
            ),
            "operations": state.operations.model_copy(update={"operations": (call,)}),
        }
    )


class MemorySnapshots:
    def __init__(self, registry: PluginRegistry):
        bindings = tuple(
            PluginBinding(
                name=PluginName(item.manifest.name),
                version=item.manifest.version,
                content_digest=item.content_digest,
                binding_message_id=MessageId("memory-bound"),
            )
            for item in registry.list_plugin_packages()
        )
        source = ContextRecord(
            context_id=MEMORY_SHARED,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Preferences",
            instructions="",
            opened_message_id=MessageId("source-opened"),
            declarations=ContextDeclarations(
                plugin_bindings=bindings,
                resource_grants=tuple(
                    ContextResourceGrant(
                        resource=SharedContextResource.MEMORY,
                        audience=ResourceAudience.CONTEXT,
                        grantee_context_id=owner,
                        export_id=None,
                        access=FileAccess.READ_WRITE,
                    )
                    for owner in (MEMORY_OWNER, MEMORY_OTHER)
                ),
            ),
        )
        callers = tuple(
            ContextRecord(
                context_id=owner,
                parent_context_id=MEMORY_SHARED,
                layer=AgentRole.WORKSPACE,
                title=str(owner),
                instructions="",
                opened_message_id=MessageId(f"opened-{owner}"),
            )
            for owner in (MEMORY_OWNER, MEMORY_OTHER)
        )
        self.states = {
            MEMORY_SHARED: ContextState(
                record=source,
                definition_pins=tuple(
                    ContextDefinitionPin.from_binding(binding) for binding in bindings
                ),
            )
        }
        self.states.update(
            (record.context_id, running_memory_state(record)) for record in callers
        )
        self.configurations = {
            record.context_id: resolve_context(ContextLineage(nodes=(source, record)))
            for record in callers
        }
        entries = tuple(
            ContextDirectoryEntry(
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
            for record in (source, *callers)
        )
        self.instance = with_views(
            build_empty_instance_state(),
            contexts=ContextDirectory(
                personal_context_id=MEMORY_SHARED, entries=entries
            ),
        )

    async def read_resource_grants(
        self, context_id: ContextId
    ) -> tuple[ContextResourceGrant, ...]:
        state = await self.current(context_id)
        return state.record.declarations.resource_grants

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.states[context_id]

    def resident_state(self, context_id: ContextId) -> ContextState:
        return self.states[context_id]

    def caller(self, context_id: ContextId) -> NativeMemoryCaller:
        """The running code of one caller Context, during its call."""

        state = self.states[context_id]
        return NativeMemoryCaller(
            context_id=context_id,
            configuration=self.configurations[context_id],
            permission_goal_epoch=state.record.permission_goal_epoch,
            security=RequestFlags(),
            inference=None,
            operation_id=MEMORY_CALL,
            claim_id=MEMORY_CLAIM,
        )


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
    snapshots = MemorySnapshots(registry)
    host_security = MemoryHostSecurity()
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
