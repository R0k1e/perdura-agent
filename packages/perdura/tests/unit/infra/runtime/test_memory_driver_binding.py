"""Real Step bindings and Data Plane memory use the same authorized held providers."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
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
from helpers.live_step_contexts import live_step_contexts
from helpers.native_filesystem_views import HeldViewLookup
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.unused_execution import reject_unused_execution_profile
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import ContextOperationPort
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import (
    OperationOrigin,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.data_plane import DataPlaneResidentContentRequest
from perdura.abi.plugin.email import EmailConnectionLifecyclePort, EmailOperationPort
from perdura.abi.plugin.gateway import GatewaySessionLifecyclePort, IMOperationPort
from perdura.abi.plugin.host_ports import PreparedEffect, kernel_op
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginBinding
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.runtime_settings import ToolRuntimeConfigServicePort
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_environment_root,
    context_filesystem_roots,
    context_media_inputs_root,
    context_memory_root,
    context_runtime_root,
)
from perdura.infra.plugin.manager import PluginManager
from perdura.infra.runtime.context_memory_access import LocalContextMemoryAccess
from perdura.infra.runtime.execution.data_plane_resolution import MemoryIndexProvider
from perdura.infra.runtime.execution.memory_filesystem import HostMemoryResource
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    BoundVfsSyscallExecutor,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import build_context_filesystem_projection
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
from perdura.kernel.execution.namespace_state import StepRuntimeMailboxHandleBinding
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.llm_wiki.memory_driver import MemoryDriver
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
from pydantic import BaseModel, ConfigDict

OWNER = ContextId("research")
SHARED = ContextId("preferences")
RUN = RunId("write")
STEP = StepId("memory-step")
PATH = "projects/perdura/okf-gaps.md"
TITLE = "Reader defects"


@dataclass(frozen=True)
class _View:
    registry: PluginRegistry


@dataclass(frozen=True)
class _SelectedRegistry:
    """Provider materialization edge; real PluginManager loaded this exact registry."""

    registry: PluginRegistry

    async def ensure(self, configuration: ResolvedContext) -> None:
        for selection in configuration.plugins:
            binding = selection.binding
            if binding is not None:
                package = self.registry.plugin_package(binding.name, binding.version)
                assert (
                    package is not None
                    and package.content_digest == binding.content_digest
                )

    def runtime_for(self, configuration: ResolvedContext) -> _View:
        return _View(self.registry)


class _Snapshots:
    def __init__(self, registry: PluginRegistry, *, enabled: bool):
        bindings = (
            tuple(
                PluginBinding(
                    name=PluginName(item.manifest.name),
                    version=item.manifest.version,
                    content_digest=item.content_digest,
                    binding_message_id=MessageId("memory-bound"),
                )
                for item in registry.list_plugin_packages()
            )
            if enabled
            else ()
        )
        source = ContextRecord(
            context_id=SHARED,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Preferences",
            instructions="",
            opened_message_id=MessageId("shared-open"),
            declarations=ContextDeclarations(
                plugin_bindings=bindings,
                resource_grants=(
                    ContextResourceGrant(
                        resource=SharedContextResource.MEMORY,
                        audience=ResourceAudience.CONTEXT,
                        grantee_context_id=OWNER,
                        export_id=None,
                        access=FileAccess.READ_WRITE,
                    ),
                ),
            ),
        )
        leaf = ContextRecord(
            context_id=OWNER,
            parent_context_id=SHARED,
            layer=AgentRole.WORKSPACE,
            title="Research",
            instructions="",
            opened_message_id=MessageId("owner-open"),
        )
        state = bind_responsible(
            ContextState(
                record=leaf,
            )
        )
        lineage = ContextLineage(nodes=(source, state.record))
        state = admit_run(
            state,
            RunInvocation(
                context_id=OWNER, run_id=RUN, operation_id=OperationId("invoke")
            ),
            lineage,
            configuration=resolve_context(
                lineage, defaults=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE)
            ),
            responsible=read_responsible(state),
            system_recovery_ceiling=3,
        )
        command = StartRun(
            context_id=OWNER,
            run_id=RUN,
            message_id=MessageId("run-started"),
            occurred_at=OccurredAt(1),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("memory-binding-test"),
            ),
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(CommandId("run-start")),
        )
        definition = next(
            item
            for item in context_commands(
                ExecutionConfig(runtime_operation_timeout_seconds=30)
            )
            if str(item.name) == "run.start"
        )
        for message in definition.decision(command, state):
            reducer = next(
                item.reducer
                for item in context_message_definitions()
                if item.name == message.meta.name
            )
            reduced = reducer(state, message)
            assert isinstance(reduced, ContextState)
            state = reduced
        step = StartStep(
            context_id=OWNER,
            run_id=RUN,
            step_id=STEP,
            seq=StepSeq(0),
            attempt=run_by_id(state, RUN).attempt,
            inbox_message_ids=(),
            message_id=MessageId("memory-step-started"),
            occurred_at=OccurredAt(2),
            source=command.source,
        )
        step_definition = next(
            item
            for item in context_commands(
                ExecutionConfig(runtime_operation_timeout_seconds=30)
            )
            if str(item.name) == "run.start_step"
        )
        for message in step_definition.decision(step, state):
            reducer = next(
                item.reducer
                for item in context_message_definitions()
                if item.name == message.meta.name
            )
            reduced = reducer(state, message)
            assert isinstance(reduced, ContextState)
            state = reduced
        self.states = {
            SHARED: ContextState(
                record=source,
                definition_pins=tuple(
                    ContextDefinitionPin.from_binding(binding) for binding in bindings
                ),
            ),
            OWNER: state,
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
            for record in (source, state.record)
        )
        self.instance = build_empty_instance_state().model_copy(
            update={
                "contexts": ContextDirectory(
                    personal_context_id=SHARED, entries=entries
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


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    statuses = PluginManager(
        PluginContext(
            plugin_name="builtin",
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        ),
        package_loader=builtin_plugin_package_snapshot,
    ).load_plugins(target_names=frozenset({"llm-wiki"}))
    assert all(status.status is PluginLoadStatus.LOADED for status in statuses)
    return registry


async def _unexpected_config(name: str) -> ToolRuntimeConfigServicePort:
    raise AssertionError(f"Unexpected runtime configuration: {name}")


@asynccontextmanager
async def _binding(root: Path, *, enabled: bool):
    registry = _registry() if enabled else PluginRegistry()
    snapshots = _Snapshots(registry, enabled=enabled)
    boundary = NativeRunOperationBoundary(root)
    coordinator = boundary.coordinator
    materializer = _SelectedRegistry(registry)
    queries = ContextRuntimeQueries(
        snapshots,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    directories = ContextDirectories(
        instance_root=root, directory=lambda: snapshots.instance.contexts
    )
    for entry in snapshots.instance.contexts.entries:
        directories.workspace(entry.intent.context_id).mkdir(
            parents=True, exist_ok=True
        )
    access = LocalContextMemoryAccess(
        snapshots,
        lambda: snapshots.instance,
        queries,
        coordinator,
        directories=directories,
    )
    run = run_by_id(snapshots.states[OWNER], RUN)
    boundary.state = snapshots.states[OWNER]
    boundary.template = replace(
        boundary.template,
        context_id=OWNER,
        origin_run_id=RUN,
        origin_step_id=STEP,
        contexts=boundary,
        access=boundary,
        commands=boundary,
        services=replace(
            boundary.template.services,
            configurations=queries,
            live_permissions=ContextLivePermissions(OWNER, queries),
        ),
    )
    async with MemoryRuntimes(
        materializer=materializer,
        access=access,
        secret_backend=build_test_secret_backend(root),
        directories=directories,
        cleanup_timeout_seconds=5,
    ) as memory:
        await memory.binding(run)
        roots = context_filesystem_roots(root, OWNER)
        filesystem = build_context_filesystem_projection(
            user_namespace=roots.workspace_namespace,
            user_owner_context_id=roots.workspace_owner_context_id,
            context_id=OWNER,
            run_id=RUN,
            roots=roots,
            user_root=(roots).workspace,
        )
        profile = SandboxProfile(
            profile_id="memory-binding",
            file_write_roots=tuple(
                str(context_memory_root(root, owner)) for owner in (OWNER, SHARED)
            ),
        )

        @asynccontextmanager
        async def current_file_policy() -> AsyncIterator[CurrentFilePolicy]:
            async with queries.current_lineage(OWNER) as lineage:
                leaf = lineage.nodes[-1]
                yield CurrentFilePolicy(
                    instance_id=LOCAL_INSTANCE_ID,
                    context_id=leaf.context_id,
                    goal_epoch=leaf.permission_goal_epoch,
                    lineage=lineage,
                )

        def build_operations(
            *,
            operation_id: OperationId,
            operation_origin: OperationOrigin,
            step_id: StepId,
            deadline: LocalDeadline,
            mailbox_handle_bindings: tuple[StepRuntimeMailboxHandleBinding, ...] = (),
        ) -> RunOwnedOperationExecutor:
            return replace(
                boundary.template,
                operation_id=operation_id,
                operation_origin=operation_origin,
                origin_step_id=step_id,
                deadline_factory=lambda: deadline,
                mailbox_handle_bindings=mailbox_handle_bindings,
            )

        unused_ports = (
            MagicMock(spec=ContextOperationPort),
            MagicMock(spec=GatewaySessionLifecyclePort),
            MagicMock(spec=EmailConnectionLifecyclePort),
            MagicMock(spec=EmailOperationPort),
            MagicMock(spec=IMOperationPort),
        )

        factory = live_step_contexts(
            runtime_root=context_runtime_root(root, OWNER),
            execution_profile_resolver=reject_unused_execution_profile,
            file_policy_resolver=current_file_policy,
            filesystem_views=HeldViewLookup(),
            context_id=OWNER,
            workspace_context_id=run.configuration.workspace_id,
            context_lineage=tuple(
                item.context_id for item in run.configuration.lineage
            ),
            run_id=RUN,
            workdir=filesystem.workdir,
            private_root=filesystem.shared_root,
            filesystem_projection=filesystem,
            environment_root=context_environment_root(root, OWNER),
            media_inputs_root=context_media_inputs_root(root, OWNER),
            shared_dir=filesystem.shared_root,
            effective_sandbox_profile=profile,
            process_boundary_resolver=lambda: ResolvedProcessBoundary(
                kind=ProcessBoundaryKind.MANAGED_PROCESS,
                guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
            ),
            settings=run.configuration.settings,
            live_permissions=ContextLivePermissions(OWNER, queries),
            pending_signals=frozenset(),
            runtime_config_resolver=_unexpected_config,
            memory_runtime_resolver=memory.resolver(run),
            run_owned_operation_builder=build_operations,
            context_operations=unused_ports[0],
            gateway_sessions=unused_ports[1],
            email_connections=unused_ports[2],
            email_operations=unused_ports[3],
            im_operations=unused_ports[4],
        )
        dispatcher = VFSDispatcher()
        for operation in MemoryDriver().ops():
            dispatcher.register_kernel_op(
                operation, owner=(OwnerScopeKind.CONTEXT, str(OWNER))
            )
        yield (
            memory,
            run,
            dispatcher,
            _MemoryExecution(
                BoundVfsSyscallExecutor(dispatcher, factory), boundary, snapshots
            ),
        )
        for unused in unused_ports:
            assert isinstance(unused, MagicMock)
            assert unused.mock_calls == []


def _arguments(owner: ContextId = OWNER):
    return {
        "context_id": str(owner),
        "entry": {
            "path": PATH,
            "type": "insight",
            "title": TITLE,
            "content": "The reader requires six frontmatter keys.",
            "description": "Use when the reader's frontmatter rules matter.",
            "tags": ["deploy"],
        },
    }


@dataclass
class _MemoryExecution:
    bound: BoundVfsSyscallExecutor
    boundary: NativeRunOperationBoundary
    snapshots: _Snapshots

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> RecordedSyscallOutcome:
        self.boundary.state = self.snapshots.states[OWNER]
        self.boundary.executor(
            str(request.name), request.arguments, operation_id=operation_id
        )
        self.snapshots.states[OWNER] = self.boundary.state
        return await self.bound.execute(
            request,
            operation_id=operation_id,
            origin=origin,
            step_id=step_id,
            deadline=deadline,
        )


async def _call(
    executor: _MemoryExecution, name: str, arguments: dict[str, object], ordinal: int
):
    return await executor.execute(
        SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments=arguments,
        ),
        operation_id=OperationId(f"memory-{ordinal}"),
        origin=StepOperationOrigin(step_id=STEP),
        step_id=STEP,
        deadline=LocalDeadline(anyio.current_time() + 30),
    )


@pytest.mark.anyio
async def test_memory_operations_and_data_plane_reach_the_same_held_context_runtimes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    walks = []
    identities = {}
    for owner in (OWNER, SHARED):
        context_memory_root(tmp_path, owner).mkdir(parents=True, exist_ok=True)
    original_filesystem = HostMemoryResource.filesystem
    original_scandir = os.scandir

    def observed_filesystem(resource, authority):
        status = resource.root.stat()
        identities[(status.st_dev, status.st_ino)] = resource.root
        return original_filesystem(resource, authority)

    def scandir(path="."):
        if isinstance(path, int):
            status = os.fstat(path)
            root = identities.get((status.st_dev, status.st_ino))
            if root is not None:
                walks.append(root)
        return original_scandir(path)

    monkeypatch.setattr(HostMemoryResource, "filesystem", observed_filesystem)
    monkeypatch.setattr(os, "scandir", scandir)
    async with _binding(tmp_path, enabled=True) as (memory, run, dispatcher, executor):
        admission_walks = len(walks)
        assert admission_walks == 0
        bound = memory.bound(context_id=OWNER, run_id=RUN)
        assert bound is not None
        seen: list[MemoryRuntime | None] = []

        async def observe(arguments, ctx):
            seen.extend(ctx.resolve_memory_runtime(owner) for owner in (OWNER, SHARED))
            return {}

        class ObserveRuntimeInput(BaseModel):
            model_config = ConfigDict(frozen=True, extra="forbid")

        async def prepare_observation(arguments, ctx):
            requirement = PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=ctx.instance_id, context_id=ctx.context_id
                ),
                level=PermissionLevel.READ,
            )

            async def execute(value: ObserveRuntimeInput, current):
                return await observe({}, current)

            return PreparedEffect(
                provider_input=ObserveRuntimeInput.model_validate(arguments),
                _execute=execute,
                requirements=(requirement,),
                ownership=(requirement,),
            )

        dispatcher.register_kernel_op(
            kernel_op("test.observe_runtime", observe, prepare=prepare_observation),
            owner=(OwnerScopeKind.CONTEXT, str(OWNER)),
        )
        provider = MemoryIndexProvider(memory)
        request = DataPlaneResidentContentRequest(context_id=OWNER, run_id=RUN)
        assert await provider(request) is None
        loaded_walks = len(walks)
        assert set(walks) == {
            runtime.resource.root for runtime in bound.runtimes.values()
        }
        assert loaded_walks == len(bound.runtimes)
        assert await provider(request) is None
        # Each read lists every store once and keeps nothing for the next.
        assert len(walks) == 2 * loaded_walks
        written = await _call(executor, "memory.write_entry", _arguments(), 1)
        assert isinstance(written, RecordedSyscallSuccess), written
        searched = await _call(
            executor,
            "memory.search_entries",
            {
                "context_id": str(OWNER),
                "query": "frontmatter keys",
                "limit": 10,
                "offset": 0,
            },
            2,
        )
        assert isinstance(searched, RecordedSyscallSuccess), searched
        shared = await _call(executor, "memory.write_entry", _arguments(SHARED), 3)
        assert isinstance(shared, RecordedSyscallSuccess), shared
        observed = await _call(executor, "test.observe_runtime", {}, 4)
        assert isinstance(observed, RecordedSyscallSuccess), observed
        assert seen[0] is bound.runtimes[OWNER]
        assert seen[1] is bound.runtimes[SHARED]
        assert (await bound.runtimes[SHARED].get(PATH)).title == TITLE
        assert (context_memory_root(tmp_path, OWNER) / PATH).is_file()
        assert written.result.value["path"] == PATH
        assert "sha256" in written.result.value
        assert [(hit["context_id"], hit["path"]) for hit in searched.result.value] == [
            (str(OWNER), PATH)
        ]
        mutation_walks = len(walks)
        index = await provider(request)
        assert index is not None and "* [projects](projects/)" in index
        assert len(walks) == mutation_walks + loaded_walks


@pytest.mark.anyio
async def test_context_holding_no_memory_runtime_is_refused_by_name(tmp_path: Path):
    async with _binding(tmp_path, enabled=False) as (memory, run, dispatcher, executor):
        assert memory.bound(context_id=OWNER, run_id=RUN) is None
        assert memory.resolver(run)(OWNER) is None
        result = await _call(executor, "memory.write_entry", _arguments(), 1)
        assert isinstance(result, RecordedSyscallFailure), result
        assert result.error.details["exception_type"] == "MemoryOwnerUnknown"
        assert str(OWNER) in result.error.developer.summary
        assert result.error.provider_called is False
        assert not (context_memory_root(tmp_path, OWNER) / PATH).exists()
