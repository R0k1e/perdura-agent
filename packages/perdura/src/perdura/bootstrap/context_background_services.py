"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

from anyio import to_thread
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.module_reference import package_module_reference
from perdura.abi.tool.availability import AgentRole
from perdura.app.communication_catch_up import CommunicationCatchUp
from perdura.app.config.service import ConfigService
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_applications import ContextOwnedApplications
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_deletion_use_cases import ContextDeletionUseCases
from perdura.app.context_run_closing import ContextRunClosing
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.delivery_executor import DurableDeliveryExecutor
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.im_setup_restart import ConfiguredSetupAccounts
from perdura.app.inbound_workspace_delivery import InboundWorkspaces
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.recorded_operation import RecordedOperationRecovery
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.app.webhook_ingress_saga import (
    CommittedIMIngressEnricher,
    CommittedWebhookIngressPlanner,
)
from perdura.app.workspace_reclaim import WorkspaceReclaim
from perdura.bootstrap.context_execution_observers import ContextExecutionObservers
from perdura.bootstrap.context_execution_services import ContextExecutionAuthorities
from perdura.infra.persistence.context.layout import context_environment_root
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.context_deletion import LocalContextDeletion
from perdura.infra.runtime.context_execution import ContextExecutionSupervisor
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.context_observer_supervisor import (
    OBSERVER_RESTART_POLICY,
    ContextObserverSupervisor,
    ObserverQuarantine,
    PendingConversationDispatcher,
)
from perdura.infra.runtime.context_residency import ContextResidencyCoordinator
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.infra.runtime.secret_operation_recovery import SecretOperationRecovery
from perdura.infra.runtime.webhook_delivery_supervisor import (
    DeferredCommittedWebhookIngressPlanner,
    WebhookDeliverySupervisor,
    load_committed_webhook_planner,
)
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
)
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
    PluginName,
)


def compose_context_observers(
    *,
    context_actors: ContextSupervisor,
    execution_authorities: ContextExecutionAuthorities,
    context_configurations: ContextRuntimeQueries,
    plugin_library_runtime: ContextHostRuntime,
    schedule: DurableScheduleExecutor,
    delivery: DurableDeliveryExecutor,
    ingress: CommunicationIngressService,
    runtime_diagnostic_sink: RuntimeDiagnosticSink,
    shutdown_deadline: float,
    shutdown_clock: SharedStopClock | None = None,
    observer_quarantine: ObserverQuarantine,
    owns_live_operation: Callable[[OperationId], bool],
) -> ContextObserverSupervisor:
    context_observers = ContextObserverSupervisor(
        diagnostics=runtime_diagnostic_sink,
        cleanup_timeout_seconds=shutdown_deadline,
        stop_clock=shutdown_clock,
        restart_policy=OBSERVER_RESTART_POLICY,
        quarantine=observer_quarantine,
        conversations=plugin_library_runtime.conversations,
        subscription_factory=context_actors.subscribe,
        schedule_reconciler=schedule,
        delivery_catch_up=CommunicationCatchUp(inbound=ingress, outbound=delivery),
        schedule_clock=SystemScheduleClock(),
        operation_recovery=RecordedOperationRecovery(
            runtime=plugin_library_runtime,
            owns_live_operation=owns_live_operation,
            setup_account_exists=ConfiguredSetupAccounts(context_configurations),
        ),
        source_bindings=EventSourceBindingRuntime(
            runtime=plugin_library_runtime,
            file_sources=execution_authorities.file_sources,
        ),
    )
    return context_observers


async def _reconcile_delegator(
    context_id: ContextId,
    *,
    directory: Callable[[], ContextDirectory],
    conversations: PendingConversationDispatcher,
) -> None:
    """Let the parent, which alone may have delegated to it, read a close."""

    entry = directory().entry(context_id)
    parent_id = None if entry is None else entry.intent.parent_context_id
    if parent_id is None:
        return
    try:
        await conversations.dispatch_pending_context_conversation(parent_id)
    except (ContextDeletedError, ContextRuntimeUnavailableError) as error:
        # A parent that cannot serve now reads the close when it next opens.
        logger.debug(
            "Context {} did not read a close: {}", parent_id, type(error).__name__
        )


def compose_context_lifecycle_services(
    *,
    approval_grants: HostApprovalGrants,
    registry: PluginRegistry,
    context_actors: ContextSupervisor,
    runtime: InstanceLifecycle,
    execution_authorities: ContextExecutionAuthorities,
    context_admission: ContextAdmissionCoordinator,
    execution: ContextExecutionSupervisor,
    execution_deadline: Callable[[], LocalDeadline],
    execution_clock: Callable[[], OccurredAt],
    package_roots: PluginPackageRootStore,
    context_configurations: ContextRuntimeQueries,
    memory_runtimes: MemoryRuntimes,
    scoped_im_runtime: ScopedIMRuntimeSupervisor,
    context_observers: ContextObserverSupervisor,
    shutdown_deadline: float,
    shutdown_clock: SharedStopClock | None = None,
    secret_operation_recovery: SecretOperationRecovery,
    activity: LogAdvanceHub,
    runtime_diagnostic_sink: RuntimeDiagnosticSink,
    config: ConfigService,
    plugin_library_runtime: ContextHostRuntime,
    enrich_committed_im_event: CommittedIMIngressEnricher,
    inbound_workspaces: InboundWorkspaces,
    task_environment_registry: TaskEnvironmentRegistry,
) -> tuple[
    ContextRunClosing,
    ContextResidencyCoordinator,
    ContextDeletionUseCases,
    WebhookDeliverySupervisor,
]:
    run_closing = ContextRunClosing(
        contexts=context_actors,
        directory=lambda: runtime.state.contexts,
        commands=execution_authorities.commands,
        coordinator=context_admission,
        execution=execution,
        deadline=execution_deadline,
        clock=execution_clock,
    )
    closing = ContextCloseCompletion(
        contexts=context_actors,
        directory=lambda: runtime.state.contexts,
        commands=execution_authorities.commands,
        coordinator=context_admission,
        deadline=execution_deadline,
        clock=execution_clock,
        begin_settlement=run_closing,
        closed=partial(
            _reconcile_delegator,
            directory=lambda: runtime.state.contexts,
            conversations=plugin_library_runtime.conversations,
        ),
    )

    async def reclaim_package_roots() -> None:
        await to_thread.run_sync(package_roots.reclaim)

    residencies = ContextResidencyCoordinator(
        instance=lambda: runtime.state,
        contexts=context_actors,
        configurations=context_configurations,
        memory=memory_runtimes,
        transports=scoped_im_runtime,
        observers=ContextExecutionObservers(
            context_observers,
            execution,
            cleanup_timeout_seconds=shutdown_deadline,
            stop_clock=shutdown_clock,
            admission=plugin_library_runtime.conversations,
        ),
        closing=closing,
        reclaim_workspace=WorkspaceReclaim(
            forwarding=plugin_library_runtime.conversations,
            definitions=lambda context_id: context_actors.artifacts_for(
                context_id
            ).message_definitions,
            contexts=context_actors,
            directory=lambda: runtime.state.contexts,
            gateways=lambda: runtime.state.gateways,
            applications=ContextOwnedApplications(context_configurations),
            commands=execution_authorities.commands,
            coordinator=context_admission,
            deadline=execution_deadline,
            clock=execution_clock,
            layer=AgentRole.CHILD,
        ),
        reclaim_cache=reclaim_package_roots,
        evict_environment=lambda context_id, still_closed: (
            task_environment_registry.evict(
                context_environment_root(config.instance_dir, context_id),
                still_closed,
            )
        ),
        secrets=secret_operation_recovery,
        subscribe=activity.subscribe,
        diagnostics=runtime_diagnostic_sink,
        cleanup_timeout_seconds=shutdown_deadline,
        stop_clock=shutdown_clock,
    )
    context_deletion = ContextDeletionUseCases(
        LocalContextDeletion(
            instance=runtime,
            contexts=context_actors,
            execution=execution,
            coordinator=context_admission,
            instance_root=config.instance_dir,
            environments=task_environment_registry,
        )
    )
    execution_authorities.workspace_deletion.bind(context_deletion)

    def resolve_telegram_webhook_planner() -> CommittedWebhookIngressPlanner:
        binding = runtime.state.plugins.binding(PluginName("telegram"))
        if binding is None:
            raise ValueError("Committed Telegram ingress requires its exact binding")
        package = registry.plugin_package(str(binding.name), str(binding.version))
        if package is None or package.content_digest != binding.content_digest:
            raise ValueError(
                "Committed Telegram ingress package differs from its binding"
            )
        module_package = package_roots.module_package(
            name=binding.name,
            content_digest=binding.content_digest,
            root=package.root,
        )
        return load_committed_webhook_planner(
            module_package,
            package_module_reference(
                module_package,
                module="perdura.plugins.builtin.telegram.committed_webhook",
                attribute="TelegramCommittedWebhookIngressPlanner",
            ),
        )

    webhook_deliveries = WebhookDeliverySupervisor(
        approval_grants=approval_grants,
        instance=runtime,
        runtime=plugin_library_runtime,
        planner=DeferredCommittedWebhookIngressPlanner(
            provider="telegram", resolve=resolve_telegram_webhook_planner
        ),
        enrich=enrich_committed_im_event,
        workspaces=inbound_workspaces,
        subscribe=activity.subscribe,
    )
    return (run_closing, residencies, context_deletion, webhook_deliveries)
