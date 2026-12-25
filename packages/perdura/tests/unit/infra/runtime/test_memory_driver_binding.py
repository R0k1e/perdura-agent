"""Bindings of running code and Data Plane memory use the same authorized held providers."""

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.config_service import build_test_secret_backend
from helpers.live_step_contexts import live_step_contexts
from helpers.memory_authority import (
    MEMORY_CLAIM,
    MEMORY_OWNER,
    MEMORY_SHARED,
    MemorySnapshots,
    memory_registry,
)
from helpers.native_filesystem_views import HeldViewLookup
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.unused_execution import reject_unused_execution_profile
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import ContextOperationPort
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOrigin,
    OperationPhase,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.abi.plugin.data_plane import DataPlaneResidentContentRequest
from perdura.abi.plugin.email import EmailConnectionLifecyclePort, EmailOperationPort
from perdura.abi.plugin.gateway import GatewaySessionLifecyclePort, IMOperationPort
from perdura.abi.plugin.host_ports import PreparedEffect, kernel_op
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.runtime_settings import ToolRuntimeConfigServicePort
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_environment_root,
    context_filesystem_roots,
    context_media_inputs_root,
    context_memory_root,
    context_runtime_root,
)
from perdura.infra.runtime.context_memory_access import LocalContextMemoryAccess
from perdura.infra.runtime.effects.driver_call import DriverCall
from perdura.infra.runtime.execution.data_plane_resolution import (
    InferenceMemoryIndexProvider,
)
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.execution.memory_filesystem import HostMemoryResource
from perdura.infra.runtime.execution.memory_runtimes import (
    MemoryRuntimes,
    RunMemoryResolver,
)
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import build_context_filesystem_projection
from perdura.kernel.context.resolution import (
    ResolvedContext,
)
from perdura.kernel.execution.namespace_state import StepRuntimeMailboxHandleBinding
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.llm_wiki.memory_driver import MemoryDriver
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from pydantic import BaseModel, ConfigDict

OWNER = MEMORY_OWNER
SHARED = MEMORY_SHARED
PATH = "projects/perdura/okf-gaps.md"
TITLE = "Reader defects"


@dataclass(frozen=True)
class _View:
    registry: PluginRegistry


@dataclass(frozen=True)
class _SelectedRegistry:
    """Provider materialization edge; the real loader filled this exact registry."""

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


async def _unexpected_config(name: str) -> ToolRuntimeConfigServicePort:
    raise AssertionError(f"Unexpected runtime configuration: {name}")


@asynccontextmanager
async def _binding(root: Path, *, enabled: bool):
    registry = memory_registry() if enabled else PluginRegistry()
    snapshots = MemorySnapshots(registry)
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
    caller = snapshots.caller(OWNER)
    boundary.state = snapshots.states[OWNER]
    boundary.template = replace(
        boundary.template,
        context_id=OWNER,
        origin_run_id=None,
        origin_step_id=None,
        operation_origin=CodeRunOperationOrigin(claim_message_id=MEMORY_CLAIM),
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
        bound = await memory.native_binding(caller)
        resolver = RunMemoryResolver(bound, run=caller, access=access)
        roots = context_filesystem_roots(root, OWNER)
        filesystem = build_context_filesystem_projection(
            user_namespace=roots.workspace_namespace,
            user_owner_context_id=roots.workspace_owner_context_id,
            context_id=OWNER,
            run_id=None,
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
            step_id: StepId | None,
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
            workspace_context_id=caller.configuration.workspace_id,
            context_lineage=tuple(
                item.context_id for item in caller.configuration.lineage
            ),
            run_id=None,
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
            settings=caller.configuration.settings,
            live_permissions=ContextLivePermissions(OWNER, queries),
            pending_signals=frozenset(),
            runtime_config_resolver=_unexpected_config,
            memory_runtime_resolver=resolver,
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
            bound,
            resolver,
            dispatcher,
            _MemoryExecution(dispatcher, factory, boundary, snapshots),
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
    dispatcher: VFSDispatcher
    contexts: Callable[..., LiveStepKernelContext]
    boundary: NativeRunOperationBoundary
    snapshots: MemorySnapshots

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        deadline: LocalDeadline,
    ) -> RecordedSyscallOutcome:
        state = self.snapshots.states[OWNER]
        self.boundary.state = state.model_copy(
            update={
                "operations": state.operations.append(
                    NativeOperationRecord(
                        host_handle_source_operation_id=None,
                        context_id=OWNER,
                        run_id=None,
                        operation_id=operation_id,
                        origin=origin,
                        request=request,
                        request_message_id=MessageId(f"{operation_id}:requested"),
                        requested_at=OccurredAt(4),
                        phase=OperationPhase.EXECUTING,
                        deadline_at=None,
                    )
                )
            }
        )
        self.snapshots.states[OWNER] = self.boundary.state
        context = self.contexts(
            request=request,
            operation_id=operation_id,
            operation_origin=origin,
            step_id=None,
            deadline=deadline,
        )
        return await DriverCall(self.dispatcher, context).run(
            request, operation_id=operation_id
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
        origin=CodeRunOperationOrigin(claim_message_id=MEMORY_CLAIM),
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
    async with _binding(tmp_path, enabled=True) as (
        bound,
        resolver,
        dispatcher,
        executor,
    ):
        admission_walks = len(walks)
        assert admission_walks == 0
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
        provider = InferenceMemoryIndexProvider(bound)
        request = DataPlaneResidentContentRequest(
            context_id=OWNER, run_id=RunId("inference")
        )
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
    async with _binding(tmp_path, enabled=False) as (
        bound,
        resolver,
        dispatcher,
        executor,
    ):
        assert bound is None
        assert resolver(OWNER) is None
        result = await _call(executor, "memory.write_entry", _arguments(), 1)
        assert isinstance(result, RecordedSyscallFailure), result
        assert result.error.details["exception_type"] == "MemoryOwnerUnknown"
        assert str(OWNER) in result.error.developer.summary
        assert result.error.provider_called is False
        assert not (context_memory_root(tmp_path, OWNER) / PATH).exists()
