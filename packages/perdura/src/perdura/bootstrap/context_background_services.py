"""Capability-family composition for the application Host."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

from anyio import to_thread
from loguru import logger
from perdura.abi.plugin.module_reference import package_module_reference
from perdura.app.communication_catch_up import CommunicationCatchUp
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_applications import ContextOwnedApplications
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_creation_finishing import RecordedCreationFinishing
from perdura.app.context_deletion_use_cases import ContextDeletionUseCases
from perdura.app.context_run_closing import ContextRunClosing
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.im_setup_restart import ConfiguredSetupAccounts
from perdura.app.recorded_operation import RecordedOperationRecovery
from perdura.app.resting_contexts import RestingContexts
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.app.webhook_ingress_saga import (
    CommittedIMIngressEnricher,
    CommittedWebhookIngressPlanner,
)
from perdura.bootstrap.context_execution_observers import ContextExecutionObservers
from perdura.bootstrap.context_services import ContextServices
from perdura.bootstrap.host_services import HostServices
from perdura.infra.inbox.scheduler import ContextScheduler
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    discard_staged_download,
)
from perdura.infra.process.exhausted_resource import failure_to_try_again
from perdura.infra.runtime.context_deletion import LocalContextDeletion
from perdura.infra.runtime.context_observer_supervisor import (
    OBSERVER_RESTART_POLICY,
    ContextObserverSupervisor,
    PendingConversationDispatcher,
)
from perdura.infra.runtime.context_provisioning import LocalContextProvisioning
from perdura.infra.runtime.context_residency import ContextResidencyCoordinator
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.infra.runtime.outbound_sends import OutboundSends
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.infra.runtime.webhook_delivery_supervisor import (
    DeferredCommittedWebhookIngressPlanner,
    WebhookDeliverySupervisor,
    load_committed_webhook_planner,
)
from perdura.kernel.inbox.next_inference import input_wakes_agent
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
    outbound: OutboundSends,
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
        communication=CommunicationCatchUp(inbound=ingress, outbound=outbound),
        schedule_clock=SystemScheduleClock(),
        operation_recovery=RecordedOperationRecovery(
            runtime=context.runtime,
            owns_live_operation=owns_live_operation,
            setup_account_exists=ConfiguredSetupAccounts(context.configurations),
            discard_file=partial(discard_staged_download, host.instance_root),
        ),
        source_bindings=EventSourceBindingRuntime(
            runtime=context.runtime,
            file_sources=context.execution_authorities.file_sources,
            refused_inputs=context.refused_inputs,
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


async def _allowed_when_recorded(_parent_id: ContextId | None) -> None:
    """A recorded creation is finished also when its parent has closed since."""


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
    RecordedCreationFinishing,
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
        rests=RestingContexts(
            contexts=context.actors,
            instance=lambda: runtime.state,
            wakes=lambda rows, entry: input_wakes_agent(
                rows, entry, context.actors.message_definitions
            ),
            execution=host.bootstrap.runtime.execution,
            applications=ContextOwnedApplications(context.configurations),
            commands=context.execution_authorities.commands,
            coordinator=context.admission,
            deadline=runtime.new_deadline,
            clock=runtime.command_time,
        ),
        release_owner=context.actors.release,
        holds_process=execution.holds_process,
        rest_seconds=host.bootstrap.runtime.residency.code_idle_reclaim_seconds,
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
    recorded_creations = RecordedCreationFinishing(
        port=LocalContextProvisioning(
            instance=runtime,
            contexts=context.actors,
            authorize=_allowed_when_recorded,
            clock=runtime.command_time,
        ),
        contexts=context.actors,
        commands=context.execution_authorities.commands,
        coordinator=context.admission,
        is_tried_again=lambda error: failure_to_try_again(error) is not None,
        deadline=runtime.new_deadline,
        clock=runtime.command_time,
    )

    def resolve_telegram_webhook_planner() -> CommittedWebhookIngressPlanner:
        binding = runtime.state.plugins.binding(PluginName("telegram"))
        if binding is None:
            raise ValueError("Committed Telegram ingress requires its exact binding")
        package = host.registry.plugin_package(str(binding.name), str(binding.version))
        if package is None or package.content_digest != binding.content_digest:
            raise ValueError(
                "Committed Telegram ingress package differs from its binding"
            )
        module_package = package.module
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
        refused_inputs=context.refused_inputs,
        tell_untaken=scoped_im_runtime.tell_untaken_answer,
        subscribe=host.activity.subscribe,
    )
    return (
        run_closing,
        residencies,
        context_deletion,
        recorded_creations,
        webhook_deliveries,
    )
