"""Capability-family composition for the application Host."""

from __future__ import annotations

from functools import partial
from hashlib import sha256

from perdura.app.code_windows import CodeWindows
from perdura.app.config.derive import project_inference_config
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.context_capabilities import ContextCapabilitiesQuery
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.app.plugin_agent_use_cases import PluginAgentUseCasesPort
from perdura.app.released_result_delivery import ReleasedResultDelivery
from perdura.bootstrap.code_page_versions import page_reader
from perdura.bootstrap.context_inference import ContextCodeInferenceExecutor
from perdura.bootstrap.context_inference_facts import ContextInferenceFacts
from perdura.bootstrap.context_services import ContextServices
from perdura.bootstrap.host_services import HostServices
from perdura.bootstrap.instance_plugin_services import InstancePluginServices
from perdura.infra.coderun.code_residency import ContextCodeRuntimeFactory
from perdura.infra.coderun.host_services import CodeHostServices
from perdura.infra.inbox.scheduler import ContextScheduler
from perdura.infra.persistence.context.layout import context_plugin_data_root
from perdura.infra.plugin.run_bound_capabilities import RunBoundCapabilities
from perdura.infra.runtime.effects.running import RunningEffects
from perdura.infra.runtime.gateway.email_operation_port import (
    StandardEmailOperationPort,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.runtime.open_connections import OpenConnections
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.primitive.identities import ContextId


def compose_context_python_runtime(
    host: HostServices,
    runtime: InstanceLifecycle,
    instance: InstancePluginServices,
    context: ContextServices,
    *,
    plugin_agent: PluginAgentUseCasesPort,
    scoped_im_runtime: ScopedIMRuntimeSupervisor,
    coordinated_im_operations: CoordinatedIMOperationPort,
    email: StandardEmailOperationPort,
) -> CodeHostServices:
    inference = partial(project_inference_config, bootstrap=host.bootstrap)

    def inference_config() -> ExperimentConfig:
        return inference(settings=runtime.state.settings)

    async def current_policy(context_id: ContextId) -> CurrentFilePolicy:
        _now, policy = await context.configurations.runtime_file_authority(context_id)
        return policy

    capabilities = RunBoundCapabilities(
        use_cases=instance.plugins,
        runtime=runtime,
        configurations=context.configurations,
        plugin_data_root=lambda context_id, name: context_plugin_data_root(
            host.instance_root, context_id
        )
        / sha256(str(name).encode()).hexdigest(),
    )
    return CodeHostServices(
        approval_grants=host.approval_grants,
        connections=OpenConnections(current_policy),
        storage_available=runtime.root_lease.available,
        instance_root=host.instance_root,
        contexts=context.actors,
        configurations=context.configurations,
        coordinator=context.admission,
        authorities=context.execution_authorities,
        bootstrap=host.bootstrap,
        security=host.security,
        inference=inference_config,
        secret_values=partial(instance.settings.read_instance_secret_values, runtime),
        active_model_metadata=lambda model_id: selected_provider_model_metadata(
            runtime.state.settings, model_id
        ),
        secret_backend=host.secret_backend,
        settings=instance.settings,
        plugins=instance.plugins,
        catalog=runtime,
        plugin_agent=plugin_agent,
        capabilities=capabilities,
        memory=context.memory_runtimes,
        scoped_im=scoped_im_runtime,
        setup_im=coordinated_im_operations,
        email=email,
        email_connections=EmailConnectionUseCases(runtime),
        profile=instance.sandbox_profile,
        environment=host.task_environments,
        context_runtime_cache=host.context_runtime_cache,
        host_environment=host.environment,
        process_boundary=host.process_boundary,
        process_registry=host.process_registry,
        process_home_registry=host.process_homes,
        spare_processes=host.spare_processes,
        upstream_proxy=host.upstream_proxy,
        session_network_route_resolver=host.network_routes,
        diagnostics=host.diagnostics,
        capture=host.capture,
        clock=runtime.command_time,
        deadline=runtime.new_deadline,
        page_reader=page_reader,
    )


def compose_context_scheduler(
    host: HostServices,
    runtime: InstanceLifecycle,
    context: ContextServices,
    python_runtime: CodeHostServices,
    running: RunningEffects,
) -> ContextScheduler:
    code_runtime_factory = ContextCodeRuntimeFactory(
        python_runtime,
        context.runtime.conversations,
        ContextCapabilitiesQuery(
            python_runtime.configurations, dashboard_url=host.dashboard_url
        ),
        context.execution_authorities.creation,
        running,
    )
    code_windows = CodeWindows()
    scheduler = ContextScheduler(
        contexts=context.actors,
        code_windows=code_windows,
        admission=context.runtime.conversations,
        configurations=context.configurations,
        code_runtime_factory=code_runtime_factory,
        code_work=code_runtime_factory,
        connections=python_runtime.connections,
        continue_code_calls=code_runtime_factory.continue_calls,
        execute_inference=ContextCodeInferenceExecutor(
            configurations=context.configurations,
            inference=python_runtime.inference,
            secret_values=python_runtime.secret_values,
            model_metadata=python_runtime.active_model_metadata,
            diagnostics=host.diagnostics,
            capture=python_runtime.capture,
            writer=context.execution_authorities.commands,
            reader=context.actors,
            clock=runtime.command_time,
            admission_deadline=runtime.new_deadline,
            execution=host.bootstrap.runtime.execution,
            workspace_routes=code_runtime_factory.workspace_routes,
            changed_sources=code_runtime_factory.changed_sources,
            facts=ContextInferenceFacts(
                python_runtime,
                holds_process=lambda owner: scheduler.holds_process(owner),
            ),
            contexts=context.actors,
            take_what_waits=context.runtime.conversations.take_what_waits,
            code_windows=code_windows,
            open_requests=context.open_requests,
        ),
        released_results=ReleasedResultDelivery(
            contexts=context.actors,
            commands=context.execution_authorities.commands,
            coordinator=context.admission,
            directory=lambda: runtime.state.contexts,
            deadline=runtime.new_deadline,
        ),
        instance_root=host.instance_root,
        clock=runtime.command_time,
        execution_config=host.bootstrap.runtime.execution,
        residency_config=host.bootstrap.runtime.residency,
        diagnostics=host.diagnostics,
    )
    return scheduler
