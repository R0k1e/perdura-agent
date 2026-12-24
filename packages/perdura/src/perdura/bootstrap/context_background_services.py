"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

from anyio import to_thread
from loguru import logger
from perdura.abi.plugin.module_reference import package_module_reference
from perdura.abi.tool.availability import AgentRole
from perdura.app.communication_catch_up import CommunicationCatchUp
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_applications import ContextOwnedApplications
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_deletion_use_cases import ContextDeletionUseCases
from perdura.app.context_run_closing import ContextRunClosing
from perdura.app.delivery_executor import DurableDeliveryExecutor
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.im_setup_restart import ConfiguredSetupAccounts
from perdura.app.recorded_operation import RecordedOperationRecovery
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.app.webhook_ingress_saga import (
    CommittedIMIngressEnricher,
    CommittedWebhookIngressPlanner,
)
from perdura.app.workspace_reclaim import WorkspaceReclaim
from perdura.bootstrap.context_execution_observers import ContextExecutionObservers
from perdura.bootstrap.context_services import ContextServices
from perdura.bootstrap.host_services import HostServices
from perdura.infra.inbox.scheduler import ContextScheduler
from perdura.infra.persistence.context.layout import context_environment_root
from perdura.infra.runtime.context_deletion import LocalContextDeletion
from perdura.infra.runtime.context_observer_supervisor import (
    OBSERVER_RESTART_POLICY,
    ContextObserverSupervisor,
    PendingConversationDispatcher,
)
from perdura.infra.runtime.context_residency import ContextResidencyCoordinator
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.infra.runtime.webhook_delivery_supervisor import (
    DeferredCommittedWebhookIngressPlanner,
    WebhookDeliverySupervisor,
    load_committed_webhook_planner,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
)
from perdura.primitive.identities import (
    ContextId,
    OperationId,
    PluginName,
)


def compose_context_observers(
    host: HostServices,
    context: ContextServices,
    *,
    schedule: DurableScheduleExecutor,
    delivery: DurableDeliveryExecutor,
    ingress: CommunicationIngressService,
    owns_live_operation: Callable[[OperationId], bool],
) -> ContextObserverSupervisor:
    return ContextObserverSupervisor(
        diagnostics=host.diagnostics,
        cleanup_timeout_seconds=host.shutdown_deadline,
        stop_clock=host.shutdown_clock,
        restart_policy=OBSERVER_RESTART_POLICY,
        quarantine=context.observer_quarantine,
        conversations=context.runtime.conversations,
        subscription_factory=context.actors.subscribe,
        schedule_reconciler=schedule,
        delivery_catch_up=CommunicationCatchUp(inbound=ingress, outbound=delivery),
        schedule_clock=SystemScheduleClock(),
        operation_recovery=RecordedOperationRecovery(
            runtime=context.runtime,
            owns_live_operation=owns_live_operation,
            setup_account_exists=ConfiguredSetupAccounts(context.configurations),
        ),
        source_bindings=EventSourceBindingRuntime(
            runtime=context.runtime,
            file_sources=context.execution_authorities.file_sources,
        ),
    )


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
    host: HostServices,
    runtime: InstanceLifecycle,
    context: ContextServices,
    *,
    execution: ContextScheduler,
    scoped_im_runtime: ScopedIMRuntimeSupervisor,
    context_observers: ContextObserverSupervisor,
    enrich_committed_im_event: CommittedIMIngressEnricher,
) -> tuple[
    ContextRunClosing,
    ContextResidencyCoordinator,
    ContextDeletionUseCases,
    WebhookDeliverySupervisor,
]:
    run_closing = ContextRunClosing(
        contexts=context.actors,
        directory=lambda: runtime.state.contexts,
        commands=context.execution_authorities.commands,
        coordinator=context.admission,
        execution=execution,
        deadline=runtime.new_deadline,
        clock=runtime.command_time,
    )
    closing = ContextCloseCompletion(
        contexts=context.actors,
        directory=lambda: runtime.state.contexts,
        commands=context.execution_authorities.commands,
        coordinator=context.admission,
        deadline=runtime.new_deadline,
        clock=runtime.command_time,
        begin_settlement=run_closing,
        closed=partial(
            _reconcile_delegator,
            directory=lambda: runtime.state.contexts,
            conversations=context.runtime.conversations,
        ),
    )

    async def reclaim_package_roots() -> None:
        await to_thread.run_sync(host.package_roots.reclaim)

    residencies = ContextResidencyCoordinator(
        instance=lambda: runtime.state,
        contexts=context.actors,
        configurations=context.configurations,
        memory=context.memory_runtimes,
        transports=scoped_im_runtime,
        observers=ContextExecutionObservers(
            context_observers,
            execution,
            cleanup_timeout_seconds=host.shutdown_deadline,
            stop_clock=host.shutdown_clock,
            admission=context.runtime.conversations,
        ),
        closing=closing,
        reclaim_workspace=WorkspaceReclaim(
            forwarding=context.runtime.conversations,
            definitions=lambda context_id: context.actors.artifacts_for(
                context_id
            ).message_definitions,
            contexts=context.actors,
            directory=lambda: runtime.state.contexts,
            gateways=lambda: runtime.state.gateways,
            applications=ContextOwnedApplications(context.configurations),
            commands=context.execution_authorities.commands,
            coordinator=context.admission,
            deadline=runtime.new_deadline,
            clock=runtime.command_time,
            layer=AgentRole.CHILD,
        ),
        reclaim_cache=reclaim_package_roots,
        evict_environment=lambda context_id, still_closed: (
            host.task_environments.evict(
                context_environment_root(host.instance_root, context_id),
                still_closed,
            )
        ),
        subscribe=host.activity.subscribe_changes,
        diagnostics=host.diagnostics,
        cleanup_timeout_seconds=host.shutdown_deadline,
        stop_clock=host.shutdown_clock,
    )
    context_deletion = ContextDeletionUseCases(
        LocalContextDeletion(
            instance=runtime,
            contexts=context.actors,
            execution=execution,
            coordinator=context.admission,
            instance_root=host.instance_root,
            environments=host.task_environments,
        )
    )
    context.execution_authorities.workspace_deletion.bind(context_deletion)

    def resolve_telegram_webhook_planner() -> CommittedWebhookIngressPlanner:
        binding = runtime.state.plugins.binding(PluginName("telegram"))
        if binding is None:
            raise ValueError("Committed Telegram ingress requires its exact binding")
        package = host.registry.plugin_package(str(binding.name), str(binding.version))
        if package is None or package.content_digest != binding.content_digest:
            raise ValueError(
                "Committed Telegram ingress package differs from its binding"
            )
        module_package = host.package_roots.module_package(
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
        approval_grants=host.approval_grants,
        instance=runtime,
        runtime=context.runtime,
        planner=DeferredCommittedWebhookIngressPlanner(
            provider="telegram", resolve=resolve_telegram_webhook_planner
        ),
        enrich=enrich_committed_im_event,
        workspaces=context.inbound_workspaces,
        subscribe=host.activity.subscribe,
    )
    return (run_closing, residencies, context_deletion, webhook_deliveries)
