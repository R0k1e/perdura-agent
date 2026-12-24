"""Native Run projections and concurrent callers share real Context memory stores.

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
from perdura.abi.execution.sandbox_policy import HostSecurity
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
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
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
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
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.config_service import build_test_secret_backend
from helpers.context_definitions import historical_context_commands as context_commands
from helpers.context_execution import (
    bind_responsible,
    read_responsible,
    responsible_descriptor,
)
from helpers.historical_step_commands import (
    RunOpeningFacts,
    StartRun,
    StartStep,
    opening_brief_message_ids,
)
from helpers.instance_state import build_empty_instance_state

MEMORY_OWNER = ContextId("research")
MEMORY_OTHER = ContextId("planning")
MEMORY_SHARED = ContextId("preferences")
MEMORY_RUN = RunId("read-write")
MEMORY_STEP = StepId("memory-step")


def running_memory_state(record: ContextRecord, source: ContextRecord) -> ContextState:
    state = bind_responsible(
        ContextState(
            record=record,
        )
    )
    lineage = ContextLineage(nodes=(source, state.record))
    state = admit_run(
        state,
        RunInvocation(
            context_id=record.context_id,
            run_id=MEMORY_RUN,
            operation_id=OperationId(f"invoke-{record.context_id}"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    runtime_source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:memory-store-reads"),
    )
    definitions = context_commands(
        ExecutionConfig(runtime_operation_timeout_seconds=30)
    )
    for name in ("run.start", "run.start_step"):
        command = (
            StartRun(
                context_id=record.context_id,
                run_id=MEMORY_RUN,
                message_id=MessageId("run-started"),
                occurred_at=OccurredAt(1),
                source=runtime_source,
                opening_facts=RunOpeningFacts(),
                opening_brief_message_ids=opening_brief_message_ids(
                    CommandId("start-run")
                ),
            )
            if name == "run.start"
            else StartStep(
                context_id=record.context_id,
                run_id=MEMORY_RUN,
                step_id=MEMORY_STEP,
                seq=StepSeq(0),
                attempt=run_by_id(state, MEMORY_RUN).attempt,
                inbox_message_ids=(),
                message_id=MessageId("step-started"),
                occurred_at=OccurredAt(2),
                source=runtime_source,
            )
        )
        definition = next(item for item in definitions if str(item.name) == name)
        for message in definition.decision(command, state):
            reducer = next(
                item.reducer
                for item in context_message_definitions()
                if item.name == message.meta.name
            )
            reduced = reducer(state, message)
            assert isinstance(reduced, ContextState)
            state = reduced
    return state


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
            (record.context_id, running_memory_state(record, source))
            for record in callers
        )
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
        self.instance = build_empty_instance_state().model_copy(
            update={
                "contexts": ContextDirectory(
                    personal_context_id=MEMORY_SHARED, entries=entries
                )
            }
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
        bound = await manager.binding(
            run_by_id(snapshots.states[MEMORY_OWNER], MEMORY_RUN)
        )
        if bound is None:
            raise RuntimeError("Memory provider did not bind")
        yield bound.runtimes[store], snapshots, directories, host_security
