"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from hashlib import sha256
from time import time

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.process_environment import HostExecutionSnapshot
from perdura.app.ablation_surfaces import (
    compactable_prefix_mode,
    projects_recorded_effect_uncertainty,
    resolved_guide_owner_exclusion,
    resolved_interrupted_operation_recovery,
    retained_turn_window,
    transcript_presentation,
)
from perdura.app.config.derive import project_inference_config
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.app.config.service import ConfigService
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_goal_completion import ContextGoalCompletion
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_agent_use_cases import PluginAgentUseCasesPort
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.bootstrap.context_code_residency import ContextCodeRuntimeFactory
from perdura.bootstrap.context_execution_services import ContextExecutionAuthorities
from perdura.bootstrap.context_inference import ContextCodeInferenceExecutor
from perdura.bootstrap.context_python_execution import ContextPythonRuntimeFactory
from perdura.bootstrap.context_run_completion import CompleteContextRun
from perdura.infra.persistence.context.layout import context_plugin_data_root
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.run_bound_capabilities import RunBoundCapabilities
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.context_execution import (
    ContextExecutionSupervisor,
)
from perdura.infra.runtime.context_goal_value_transfer import (
    FilesystemGoalResultTransfer,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.agent_projection_binding import (
    AgentProjectionResolverFactory,
)
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.execution.network_routes import (
    RunSessionNetworkRouteResolver,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.execution.task_environment_cache import protected_storage
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.gateway.email_operation_port import (
    StandardEmailOperationPort,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub
from perdura.infra.telemetry.otel import BindableLocalTraceCapture
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt_segments import RetainedDefinitionSegment
from perdura.kernel.execution.step_prompt_record import recorded_definition_segment
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.continuation_planner import CurrentStateRunContinuationPlanner
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
from perdura.primitive.identities import ContextId, OccurredAt, StepId


def compose_context_python_runtime(
    *,
    goal_grants: GoalApprovalGrants,
    bootstrap: FinalBootstrapConfig,
    runtime: InstanceLifecycle,
    plugins: PluginUseCases,
    context_configurations: ContextRuntimeQueries,
    secret_backend: SecretOperationBackend,
    config: ConfigService,
    context_actors: ContextSupervisor,
    memory_runtimes: MemoryRuntimes,
    context_admission: ContextAdmissionCoordinator,
    execution_authorities: ContextExecutionAuthorities,
    security: SecurityConfig,
    settings: SettingsUseCases,
    plugin_agent: PluginAgentUseCasesPort,
    scoped_im_runtime: ScopedIMRuntimeSupervisor,
    coordinated_im_operations: CoordinatedIMOperationPort,
    email: StandardEmailOperationPort,
    sandbox_profile: ContextRunSandboxProfileResolver,
    task_environment_registry: TaskEnvironmentRegistry,
    context_runtime_cache: CacheArea,
    host_environment: HostExecutionSnapshot,
    process_boundary: ResolvedProcessBoundary,
    process_registry: ProcessRegistry,
    process_home_registry: ProcessHomeRegistry,
    zmq_hub: ZMQHub,
    spare_processes: SpareSandboxProcesses,
    upstream_proxy: TaskEgressUpstreamProxy | None,
    task_session_network_route_resolver: RunSessionNetworkRouteResolver,
    runtime_diagnostic_sink: RuntimeDiagnosticSink,
    completion_capture: BindableLocalTraceCapture,
) -> tuple[
    ContextPythonRuntimeFactory,
    AgentProjectionResolverFactory,
    Callable[[], OccurredAt],
    Callable[[], LocalDeadline],
    Callable[[], ExperimentConfig],
]:
    def execution_clock() -> OccurredAt:
        return OccurredAt(time())

    execution_deadline = partial(
        create_local_deadline,
        bootstrap.runtime.step_execution.runtime_operation_timeout_seconds,
    )
    inference = partial(project_inference_config, bootstrap=bootstrap)

    def inference_config() -> ExperimentConfig:
        return inference(settings=runtime.state.settings)

    capabilities = RunBoundCapabilities(
        use_cases=plugins,
        runtime=runtime,
        configurations=context_configurations,
        secret_backend=secret_backend,
        plugin_data_root=lambda run, name: context_plugin_data_root(
            config.instance_dir, run.invocation.context_id
        )
        / sha256(str(name).encode()).hexdigest(),
    )
    projection = AgentProjectionResolverFactory(
        configurations=context_configurations,
        core_guides=lambda context_id: context_actors.artifacts_for(context_id).guides,
        capabilities=capabilities,
        memory=memory_runtimes,
        guide_owner_exclusion_factory=partial(
            resolved_guide_owner_exclusion, bootstrap.runtime.ablation
        ),
        step_compute_seconds=bootstrap.runtime.step_execution.runtime_operation_timeout_seconds,
        process_boundary=process_boundary,
    )
    python_runtime = ContextPythonRuntimeFactory(
        goal_grants=goal_grants,
        storage_available=runtime.root_lease.available,
        instance_root=config.instance_dir,
        contexts=context_actors,
        configurations=context_configurations,
        coordinator=context_admission,
        authorities=execution_authorities,
        bootstrap=bootstrap,
        security=security,
        inference=inference_config,
        secret_values=partial(settings.read_instance_secret_values, runtime),
        active_model_metadata=lambda model_id: selected_provider_model_metadata(
            runtime.state.settings, model_id
        ),
        secret_backend=secret_backend,
        settings=settings,
        plugins=plugins,
        catalog=runtime,
        plugin_agent=plugin_agent,
        capabilities=capabilities,
        memory=memory_runtimes,
        scoped_im=scoped_im_runtime,
        setup_im=coordinated_im_operations,
        email=email,
        email_connections=EmailConnectionUseCases(runtime),
        profile=sandbox_profile,
        environment=task_environment_registry,
        context_runtime_cache=context_runtime_cache,
        protected_roots=protected_storage(config.instance_dir),
        host_environment=host_environment,
        process_boundary=process_boundary,
        process_registry=process_registry,
        process_home_registry=process_home_registry,
        zmq=zmq_hub,
        spare_processes=spare_processes,
        upstream_proxy=upstream_proxy,
        session_network_route_resolver=task_session_network_route_resolver,
        diagnostics=runtime_diagnostic_sink,
        capture=completion_capture,
        clock=execution_clock,
        deadline=execution_deadline,
    )
    return (
        python_runtime,
        projection,
        execution_clock,
        execution_deadline,
        inference_config,
    )


def compose_context_continuation(
    *,
    context_actors: ContextSupervisor,
    inference_config: Callable[[], ExperimentConfig],
    bootstrap: FinalBootstrapConfig,
) -> tuple[
    Callable[..., Awaitable[RetainedDefinitionSegment | None]],
    Callable[..., CurrentStateRunContinuationPlanner],
]:
    async def retained_front(
        *, state: ContextState, step_id: StepId
    ) -> RetainedDefinitionSegment | None:
        snapshot = assemble_recorded_prompt(step_id, state)
        return None if snapshot is None else recorded_definition_segment(snapshot)

    def continuation_planner(
        *, context_id: ContextId
    ) -> CurrentStateRunContinuationPlanner:
        configured = inference_config()
        window = retained_turn_window(
            bootstrap.runtime.ablation,
            observation_window=configured.observation_window,
            observation_window_ceiling=configured.observation_window_ceiling,
        )
        return CurrentStateRunContinuationPlanner(
            message_definitions=context_actors.artifacts_for(
                context_id
            ).message_definitions,
            retained_turn_window=window,
            compactable_prefix_mode=compactable_prefix_mode(
                bootstrap.runtime.ablation, window=window
            ),
            context_budget_measured_factor=configured.context_budget_measured_factor,
            context_budget_estimated_factor=configured.context_budget_estimated_factor,
            model_context_windows={
                name: model.context_window for name, model in configured.models.items()
            },
            code_context_keep_steps=configured.code_context_keep_steps,
            replay_retained_calls=True,
        )

    return (retained_front, continuation_planner)


def compose_context_execution_supervisor(
    *,
    context_actors: ContextSupervisor,
    context_configurations: ContextRuntimeQueries,
    python_runtime: ContextPythonRuntimeFactory,
    projection: AgentProjectionResolverFactory,
    continuation_planner: Callable[..., CurrentStateRunContinuationPlanner],
    retained_front: Callable[..., Awaitable[RetainedDefinitionSegment | None]],
    execution_authorities: ContextExecutionAuthorities,
    context_admission: ContextAdmissionCoordinator,
    execution_deadline: Callable[[], LocalDeadline],
    config: ConfigService,
    execution_clock: Callable[[], OccurredAt],
    bootstrap: FinalBootstrapConfig,
    runtime_diagnostic_sink: RuntimeDiagnosticSink,
    code_runtime_factory: ContextCodeRuntimeFactory | None = None,
) -> ContextExecutionSupervisor:
    execution = ContextExecutionSupervisor(
        contexts=context_actors,
        configurations=context_configurations,
        runtime_factory=python_runtime,
        code_runtime_factory=code_runtime_factory,
        execute_inference=(
            ContextCodeInferenceExecutor(
                configurations=context_configurations,
                inference=python_runtime.inference,
                secret_values=python_runtime.secret_values,
                diagnostics=runtime_diagnostic_sink,
                capture=python_runtime.capture,
                writer=execution_authorities.commands,
                reader=context_actors,
                clock=execution_clock,
                admission_deadline=execution_deadline,
                execution=bootstrap.runtime.step_execution,
                workspace_routes=code_runtime_factory.workspace_routes,
                state_access=context_actors,
            )
            if code_runtime_factory is not None
            else None
        ),
        projection_factory=projection,
        continuation_planner_factory=continuation_planner,
        retained_front=retained_front,
        opening_facts=projection.opening_facts(),
        complete_run=CompleteContextRun(
            context_configurations,
            ContextGoalCompletion(
                contexts=context_actors,
                commands=execution_authorities.commands,
                coordinator=context_admission,
                deadline=execution_deadline,
                return_values=FilesystemGoalResultTransfer(
                    config.instance_dir, execution_clock
                ),
            ),
        ),
        step_admission=execution_authorities.step_admission,
        filesystem=execution_authorities.filesystem,
        instance_root=config.instance_dir,
        clock=execution_clock,
        execution_config=bootstrap.runtime.step_execution,
        residency_config=bootstrap.runtime.residency,
        diagnostics=runtime_diagnostic_sink,
        operation_recovery=resolved_interrupted_operation_recovery(
            bootstrap.runtime.ablation
        ),
        project_effect_uncertainty=projects_recorded_effect_uncertainty(
            bootstrap.runtime.ablation
        ),
        transcript_presentation=transcript_presentation(bootstrap.runtime.ablation),
    )
    return execution
