"""Production sandbox launch from one admitted Context and Run."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import HostExecutionSnapshot
from perdura.abi.execution.sandbox import IZmqHub, SandboxProfile
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_artifacts_root,
    context_runtime_root,
    core_dump_root,
    writable_artifact_roots,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_shared_blob_owners_root,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.network_routes import (
    RunSessionNetworkRouteResolver,
    no_run_session_network_routes,
)
from perdura.infra.runtime.execution.python_runtime_source import PythonRuntimeSource
from perdura.infra.runtime.execution.run_network_admission import (
    RunNetworkAdmissionFactory,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.execution.sandbox_step_adapter import SandboxStepProcess
from perdura.infra.runtime.execution.sandbox_tool_surface import (
    SandboxRuntimeQueries,
    SandboxToolSurfaceResolver,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    NativeExecutionContextBuilder,
    NativeFilesystemViews,
)
from perdura.infra.runtime.sandbox.process import SandboxLaunchConfig, SandboxProcess
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.infra.runtime.sandbox.temp_root import (
    allocate_sandbox_socket_path,
)
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.primitive.durable_io import make_directories


class RunSandboxProfileResolver(Protocol):
    def __call__(
        self,
        *,
        activation: RunActivation,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
        constructor_private_tmp: bool,
        runtime_ipc_root: Path | None = None,
        isolation_released: bool = False,
        constructs_process_home: bool = True,
    ) -> CompiledRunSandboxProfile: ...

    def publication_profile(
        self,
        *,
        activation: RunActivation,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
    ) -> SandboxProfile: ...

    def compile_for_owner(
        self,
        *,
        policy: CurrentFilePolicy,
        configuration: ResolvedContext,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
        constructor_private_tmp: bool,
        runtime_ipc_root: Path | None,
        isolation_released: bool,
        publication_only: bool,
        constructs_process_home: bool,
    ) -> CompiledRunSandboxProfile:
        """The profile of a Context's own files, for code that names no Run."""
        ...


class SandboxLaunchConfigFactory(Protocol):
    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> SandboxLaunchConfig: ...


@dataclass(frozen=True)
class LiveSandboxLaunchConfigFactory:
    task_dotenv: CapturedTaskDotenv
    security_config: SecurityConfig
    task_egress_upstream_proxy: TaskEgressUpstreamProxy | None
    zmq_hub: IZmqHub
    host_environment: HostExecutionSnapshot
    process_boundary: ResolvedProcessBoundary
    process_registry: ProcessRegistry
    process_home_registry: ProcessHomeRegistry
    filesystem_views: NativeFilesystemViews
    configurations: SandboxRuntimeQueries
    sandbox_profile_resolver: RunSandboxProfileResolver
    tool_surface_resolver: SandboxToolSurfaceResolver
    network_admission_factory: RunNetworkAdmissionFactory
    python_runtime_source: Callable[[], Awaitable[PythonRuntimeSource]]
    storage_available: Callable[[], bool] | None = None
    session_network_route_resolver: RunSessionNetworkRouteResolver = (
        no_run_session_network_routes
    )
    spare_processes: SpareSandboxProcesses | None = None

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> SandboxLaunchConfig:
        if self.storage_available is not None and not self.storage_available():
            raise RuntimeError("The Instance storage authority is unavailable")
        invocation = activation.run.invocation
        context_id, run_id = invocation.context_id, invocation.run_id
        root = instance_root.resolve()
        runtime_root = context_runtime_root(root, context_id)
        artifacts_root = context_runtime_artifacts_root(root, context_id)
        environment_root = context_environment_root(root, context_id)
        media_inputs_root = context_media_inputs_root(root, context_id)
        projection = filesystem
        if (projection.context_id, projection.run_id) != (context_id, run_id):
            raise ValueError("Sandbox launch filesystem belongs to another Run")
        surface = self.tool_surface_resolver(instance_root=root, activation=activation)
        boundary = resolve_boundary_for_mode(
            self.process_boundary,
            activation.sandbox,
        )

        def runtime_ipc_profile(
            runtime_ipc_root: Path | None,
        ) -> CompiledRunSandboxProfile:
            return self.sandbox_profile_resolver(
                activation=activation,
                projection=projection,
                runtime_root=runtime_root,
                environment_root=environment_root,
                media_inputs_root=media_inputs_root,
                constructor_private_tmp=boundary.kind is ProcessBoundaryKind.BWRAP
                and not boundary.isolation_released,
                runtime_ipc_root=runtime_ipc_root,
                isolation_released=boundary.isolation_released,
                constructs_process_home=boundary.kind is ProcessBoundaryKind.BWRAP
                and not boundary.isolation_released,
            )

        compiled = runtime_ipc_profile(None)

        make_directories(projection.workdir)
        identity = derive_run_runtime_identity(context_id, run_id, activation.attempt)
        make_directories(core_dump_root(artifacts_root, identity))
        for artifact_root in writable_artifact_roots(
            artifacts_root, media_inputs_root, is_symlink=Path.is_symlink
        ):
            make_directories(artifact_root)
        # The profile binds the package cache writable for every launch, and
        # bwrap needs a source to bind before the package service has run.
        make_directories(runtime_root / "package-cache")
        selected = self.configurations.runtime_for(
            activation.run.configuration
        ).registry
        routes = self.session_network_route_resolver(activation=activation)
        return SandboxLaunchConfig(
            spare_processes=self.spare_processes,
            task_dotenv=self.task_dotenv,
            storage_available=self.storage_available,
            environment_root=environment_root,
            python_runtime_source=self.python_runtime_source,
            runtime_artifacts_root=artifacts_root,
            media_inputs_root=media_inputs_root,
            workdir=projection.workdir,
            private_root=projection.shared_root,
            shared_blob_owners_root=instance_shared_blob_owners_root(root),
            context_id=context_id,
            run_id=run_id,
            security_config=self.security_config,
            task_egress_upstream_proxy=self.task_egress_upstream_proxy,
            runtime_identity=identity,
            zmq_hub=self.zmq_hub,
            host_environment=self.host_environment,
            venv_python=surface.venv_python,
            silence_timeout=self.security_config.sandbox_silence_timeout,
            high_water_mark=self.security_config.sandbox_zmq_hwm,
            handle_classes=selected.handle_classes,
            builtin_module_specs=surface.builtin_module_specs,
            top_level_tool_specs=surface.top_level_tool_specs,
            sandbox_ctx_setter_spec={
                "module": "perdura.abi.execution.current_context",
                "callable": "set_sandbox_ctx",
            },
            timezone_name=activation.settings.user_timezone,
            provider_env_mutators=selected.provider_registry.sandbox_env_mutators(
                chain=contribution_owner_chain(
                    context_lineage=tuple(
                        item.context_id for item in activation.run.configuration.lineage
                    )
                )
            ),
            tool_docs_snapshot=surface.tool_docs_snapshot,
            sandbox_profile=compiled.profile,
            filesystem_sources=compiled.sources,
            filesystem_ownership=compiled.ownership,
            filesystem_bindings=compiled.bindings,
            runtime_ipc_profile=runtime_ipc_profile,
            filesystem_views=self.filesystem_views,
            process_boundary=boundary,
            process_registry=self.process_registry,
            process_home_registry=self.process_home_registry,
            egress_socket_path=allocate_sandbox_socket_path("perdura-eg"),
            network_admission=self.network_admission_factory(
                activation=activation,
                filesystem=projection,
            ),
            task_session_controlled_routes=routes.controlled,
        )


@dataclass(frozen=True)
class LiveSandboxStepProcessFactory:
    launch_config_factory: SandboxLaunchConfigFactory

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
        execution_context_builder: NativeExecutionContextBuilder,
    ) -> SandboxStepProcess:
        return SandboxProcess(
            replace(
                self.launch_config_factory(
                    instance_root=instance_root.resolve(),
                    activation=activation,
                    filesystem=filesystem,
                ),
                execution_context_builder=execution_context_builder,
            )
        )
