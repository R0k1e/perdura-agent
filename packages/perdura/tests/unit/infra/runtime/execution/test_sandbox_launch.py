"""The production launch binds exact native owners, paths and selected capabilities."""

import json
import queue
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.host_environment import real_host_execution_snapshot
from helpers.plugin_acquisition_context import CurrentPermissionOperations
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.sandbox_launch_environment import absent_task_dotenv
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    TaskEgressUpstreamProxy,
    TaskSessionControlledEgressRoute,
    TaskSessionNetworkRoutes,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_filesystem_roots,
    context_media_inputs_root,
    context_runtime_artifacts_root,
    writable_artifact_roots,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.python_runtime_source import PythonRuntimeSource
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.execution.sandbox_launch import (
    LiveSandboxLaunchConfigFactory,
)
from perdura.infra.runtime.execution.sandbox_tool_surface import SandboxToolSurface
from perdura.infra.runtime.sandbox.blob_store import (
    BlobPurpose,
    SharedBlobStore,
    create_shared_blob_journal,
    read_shm,
)
from perdura.infra.runtime.sandbox.exec_output import shm_put_python_value_impl
from perdura.infra.runtime.sandbox.held_filesystem_view import NativeFilesystemViews
from perdura.infra.runtime.sandbox.process import SandboxLaunchConfig, SandboxProcess
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.process_ipc import dispatch_message
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
    build_context_filesystem_projection,
)
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.termination import core_dump_path
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OperationId,
    RunId,
)


@dataclass(frozen=True)
class SelectedQueries:
    registry: PluginRegistry

    def runtime_for(self, configuration: ResolvedContext) -> "SelectedQueries":
        return self


class ProfileResolver:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.projections: list[ContextFilesystemProjection] = []

    def _resolver(self) -> ContextRunSandboxProfileResolver:
        return ContextRunSandboxProfileResolver(
            instance_root=self.root,
            task_environment_cache_root=self.root / "sealed-cache",
            host_environment=real_host_execution_snapshot(HOME=str(self.root / "home")),
            host_execution=HostExecutionPolicy(
                host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL
            ),
            protected_storage_roots=lambda: (),
            protected_storage_directories=lambda: (),
            sealed_runtime_roots=lambda _: (),
            plugin_packages=lambda _: (),
        )

    def __call__(
        self,
        *,
        activation: RunActivation,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
        isolation_released: bool = False,
        constructor_private_tmp: bool = False,
        runtime_ipc_root: Path | None = None,
        constructs_process_home: bool = True,
    ) -> CompiledRunSandboxProfile:
        self.projections.append(projection)
        return self._resolver()(
            activation=activation,
            projection=projection,
            runtime_root=runtime_root,
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
            isolation_released=isolation_released,
            constructor_private_tmp=constructor_private_tmp,
            runtime_ipc_root=runtime_ipc_root,
            constructs_process_home=constructs_process_home,
        )

    def publication_profile(
        self,
        *,
        activation: RunActivation,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
    ) -> SandboxProfile:
        return self._resolver().publication_profile(
            activation=activation,
            projection=projection,
            runtime_root=runtime_root,
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
        )


class SurfaceResolver:
    def __call__(
        self, *, instance_root: Path, activation: RunActivation
    ) -> SandboxToolSurface:
        return SandboxToolSurface(
            builtin_module_specs=(),
            top_level_tool_specs=(),
            tool_docs_snapshot=None,
            venv_python=None,
        )


class ActivationLineage:
    def __init__(self, activation):
        self.activation = activation

    async def lineage(self, context_id):
        assert context_id == self.activation.file_policy.context_id
        return self.activation.file_policy.lineage


def network_admission(*, activation, filesystem, operation_origin=None):
    return CurrentPermissionOperations(
        ContextLivePermissions(
            activation.file_policy.context_id, ActivationLineage(activation)
        )
    )


async def unused_python_source() -> PythonRuntimeSource:
    raise AssertionError("IPC launch metadata fixture must not start an interpreter")


def activation(owner: str, attempt: int = 1) -> RunActivation:
    context_id = ContextId(owner)
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title=owner,
                goal="",
                goal_signature=ContextGoalSignature(),
                opened_message_id=MessageId("open"),
            )
        )
    )
    run_id = RunId("same-run-id")
    lineage = ContextLineage(nodes=(state.record,))
    state = admit_run(
        state,
        RunInvocation(
            context_id=context_id, run_id=run_id, operation_id=OperationId("start")
        ),
        lineage,
        configuration=resolve_context(
            lineage, defaults=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE)
        ),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )

    return RunActivation(
        file_policy=CurrentFilePolicy(
            instance_id=InstanceId("sandbox-launch"),
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(state.record,)),
        ),
        run=state.run(run_id),
        goal_signature=state.record.goal_signature,
        attempt=AttemptOrdinal(attempt),
        settings=state.run(run_id).configuration.settings,
    )


def filesystem(root: Path, value: RunActivation) -> ContextFilesystemProjection:
    invocation = value.run.invocation
    return build_context_filesystem_projection(
        user_namespace=FilesystemNamespace.TASK,
        user_owner_context_id=invocation.context_id,
        context_id=invocation.context_id,
        run_id=invocation.run_id,
        roots=context_filesystem_roots(root, invocation.context_id),
        user_root=(context_filesystem_roots(root, invocation.context_id)).workspace,
    )


async def test_launch_isolates_contexts_and_attempts_with_the_same_run_id(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    profiles = ProfileResolver(tmp_path)
    selected_registry = PluginRegistry()
    proxy = TaskEgressUpstreamProxy(endpoint="http://127.0.0.1:9080")

    def routes(*, activation: RunActivation) -> TaskSessionNetworkRoutes:
        return TaskSessionNetworkRoutes(
            controlled=(
                TaskSessionControlledEgressRoute(
                    task_destination=NetworkDestinationRequirement(
                        host=f"mirror-{activation.run.invocation.context_id}.perdura.test",
                        port=19876 + activation.attempt,
                    ),
                    host_source=NetworkDestinationRequirement(
                        host="127.0.0.1", port=19876 + activation.attempt
                    ),
                ),
            )
        )

    factory = LiveSandboxLaunchConfigFactory(
        security_config=SecurityConfig(),
        task_egress_upstream_proxy=proxy,
        zmq_hub=ZMQHub(),
        host_environment=real_host_execution_snapshot(),
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        process_registry=process_registry,
        process_home_registry=ProcessHomeRegistry(process_registry),
        configurations=SelectedQueries(selected_registry),
        filesystem_views=NativeFilesystemViews(),
        sandbox_profile_resolver=profiles,
        tool_surface_resolver=SurfaceResolver(),
        network_admission_factory=network_admission,
        python_runtime_source=unused_python_source,
        task_dotenv=absent_task_dotenv(workdir=tmp_path, private_root=tmp_path),
        session_network_route_resolver=routes,
    )
    first = factory(
        instance_root=tmp_path,
        activation=activation("first"),
        filesystem=filesystem(tmp_path, activation("first")),
    )
    assert all(
        path.is_dir()
        for path in writable_artifact_roots(
            first.runtime_artifacts_root,
            first.media_inputs_root,
            is_symlink=Path.is_symlink,
        )
    )
    dump = core_dump_path(first.runtime_artifacts_root, first.runtime_identity)
    assert dump.parent.is_dir()
    assert list(dump.parent.iterdir()) == []
    other = factory(
        instance_root=tmp_path,
        activation=activation("other"),
        filesystem=filesystem(tmp_path, activation("other")),
    )
    restarted = factory(
        instance_root=tmp_path,
        activation=activation("first", 2),
        filesystem=filesystem(tmp_path, activation("first", 2)),
    )
    assert (
        len(
            {first.runtime_identity, other.runtime_identity, restarted.runtime_identity}
        )
        == 3
    )
    assert first.run_id == other.run_id
    assert (
        first.task_session_controlled_routes
        == routes(activation=activation("first")).controlled
    )
    assert (
        other.task_session_controlled_routes
        == routes(activation=activation("other")).controlled
    )
    assert (
        restarted.task_session_controlled_routes
        == routes(activation=activation("first", 2)).controlled
    )
    assert first.handle_classes is selected_registry.handle_classes
    assert other.handle_classes is selected_registry.handle_classes
    assert first.context_id != other.context_id
    assert first.private_root != other.private_root
    assert restarted.environment_root == first.environment_root
    assert restarted.runtime_artifacts_root == first.runtime_artifacts_root
    roots = context_filesystem_roots(tmp_path, ContextId("first"))
    assert first.private_root == roots.shared
    assert first.workdir == roots.workspace
    assert first.environment_root == context_environment_root(
        tmp_path, ContextId("first")
    )
    assert first.runtime_artifacts_root == context_runtime_artifacts_root(
        tmp_path, ContextId("first")
    )
    assert first.media_inputs_root == context_media_inputs_root(
        tmp_path, ContextId("first")
    )
    assert profiles.projections[0].context_id == first.context_id
    assert profiles.projections[0].run_id == first.run_id
    assert first.task_egress_upstream_proxy == proxy
    assert first.network_admission.live.context_id == first.context_id

    admitted = activation("first")
    narrowed = filesystem(tmp_path, admitted).model_copy(
        update={
            "workspace_access": FileAccess.READ_ONLY,
            "memory_root": tmp_path / "authorized-memory",
        }
    )
    narrowed_launch = factory(
        instance_root=tmp_path, activation=admitted, filesystem=narrowed
    )
    assert profiles.projections[-1] == narrowed
    assert narrowed_launch.workdir == narrowed.workdir

    await _assert_shared_memory_runtime_ownership(first, (other, restarted))


async def _assert_shared_memory_runtime_ownership(
    owner: SandboxLaunchConfig, foreign: tuple[SandboxLaunchConfig, ...]
) -> None:
    store = SharedBlobStore(
        journal_directory=create_shared_blob_journal(
            owner.runtime_artifacts_root / "shared-blob-owners"
        )
    )
    process = SandboxProcess(owner, blob_store=store)
    foreign_processes = tuple(SandboxProcess(launch) for launch in foreign)
    # A started sandbox acquires its private Linux shm directory first.
    store.prepare()
    write_queue: queue.SimpleQueue[list[bytes] | None] = queue.SimpleQueue()
    context = SandboxProcessContext(
        patch={"shared_blob_journal_directory": str(store.journal_directory)},
        workdir=str(owner.workdir),
        context_id=owner.context_id,
        run_id=owner.run_id,
        runtime_identity=owner.runtime_identity,
        blob_namespace=store.namespace,
        write_queue=write_queue,
    )
    uid = shm_put_python_value_impl(
        context, {"answer": 42}, purpose=BlobPurpose.PYTHON_VALUE_TRANSFER.value
    )
    parts = write_queue.get_nowait()
    assert parts is not None
    wire = json.loads(parts[1])
    try:
        for foreign_process in foreign_processes:
            with pytest.raises(ValueError, match="namespace"):
                dispatch_message(foreign_process, wire)
        dispatch_message(process, wire)
        for foreign_launch in foreign:
            with pytest.raises(ValueError, match="ownership or purpose mismatch"):
                store.consume(
                    uid,
                    expected_purpose=BlobPurpose.PYTHON_VALUE_TRANSFER,
                    runtime_identity=foreign_launch.runtime_identity,
                )
        transferred = await process.consume_python_value_transfer(uid)
        assert transferred.payload == dump_namespace({"answer": 42})
    finally:
        await process.aclose()
        for foreign_process in foreign_processes:
            await foreign_process.aclose()


def test_context_python_value_transfer_uses_its_private_ipc_capability(
    tmp_path: Path,
) -> None:
    directory = create_shared_blob_journal(tmp_path / "owners")
    store = SharedBlobStore(journal_directory=directory)
    store.prepare()
    write_queue: queue.SimpleQueue[list[bytes] | None] = queue.SimpleQueue()
    context = SandboxProcessContext(
        patch={"shared_blob_journal_directory": str(directory)},
        blob_namespace=store.namespace,
        workdir=str(tmp_path),
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        runtime_identity="runtime-1",
        write_queue=write_queue,
    )
    try:
        transfer = SandboxCtxBus(context).export_python_value({"answer": 42})
        parts = write_queue.get_nowait()
        assert parts is not None
        message = json.loads(parts[1].decode("utf-8"))

        assert read_shm(transfer.shared_memory_uid, namespace=store.namespace) == {
            "answer": 42
        }
        assert message["uid"] == transfer.shared_memory_uid
        assert message["type"] == "shm_created"
        assert message["context_id"] == str(context.context_id)
        assert message["run_id"] == context.run_id
        assert parts[0] == context.ipc_capability.encode()
        assert message["purpose"] == BlobPurpose.PYTHON_VALUE_TRANSFER.value
    finally:
        store.retire()
