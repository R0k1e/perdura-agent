"""Replay committed webhook ingress effects while the Host is live."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from anyio import CancelScope
from loguru import logger
from perdura.abi.notice.message import Message
from perdura.abi.plugin.gateway import CommittedIMIngressIntent
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.app.inbound_workspace_delivery import InboundWorkspaces
from perdura.app.refused_inputs import RefusedInputs
from perdura.app.webhook_ingress_saga import (
    CommittedIMIngressEnricher,
    CommittedWebhookIngressPlanner,
    CommittedWebhookIngressSaga,
    UntakenAnswers,
)
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.kernel.actor.log_advance import LogAdvanceSubscription
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.instance.webhook_delivery_state import WebhookDeliveryRecord
from perdura.kernel.instance.webhooks import (
    WEBHOOK_DELIVERY_RECEIVED,
    WebhookEndpointConfig,
)


@dataclass(frozen=True)
class DeferredCommittedWebhookIngressPlanner:
    """Acquire provider parsing only for a matching committed delivery."""

    provider: str
    resolve: Callable[[], CommittedWebhookIngressPlanner]

    def plan(
        self,
        endpoint: WebhookEndpointConfig,
        committed: Message,
        *,
        connection_name: str,
        agent_identity: str = "",
    ) -> tuple[CommittedIMIngressIntent, ...]:
        if endpoint.provider != self.provider:
            return ()
        return self.resolve().plan(
            endpoint,
            committed,
            connection_name=connection_name,
            agent_identity=agent_identity,
        )


def load_committed_webhook_planner(
    package: PluginModulePackage,
    reference: PluginCallableReference,
) -> CommittedWebhookIngressPlanner:
    """Resolve a stateless provider planner through the package module owner."""

    implementation = PLUGIN_MODULE_LOADER.resolve(package, reference)
    if not isinstance(implementation, type):
        raise TypeError("Committed webhook planner reference must name a class")
    planner = implementation()
    if not isinstance(planner, CommittedWebhookIngressPlanner):
        raise TypeError("Committed webhook planner must implement plan")
    return planner


class WebhookDeliverySupervisor:
    """Catch up committed deliveries and route each one once by its MessageId."""

    def __init__(
        self,
        *,
        approval_grants: HostApprovalGrants,
        instance: InstanceLifecycle,
        runtime: ContextHostRuntime,
        planner: CommittedWebhookIngressPlanner,
        enrich: CommittedIMIngressEnricher,
        workspaces: InboundWorkspaces,
        refused_inputs: RefusedInputs,
        tell_untaken: UntakenAnswers,
        subscribe: Callable[[], LogAdvanceSubscription],
    ) -> None:
        self._instance = instance
        self._runtime = runtime
        self._saga = CommittedWebhookIngressSaga(
            planner,
            approval_grants=approval_grants,
            enrich=enrich,
            workspaces=workspaces,
            refused_inputs=refused_inputs,
            always_allow=AlwaysAllowSettings(instance),
            tell_untaken=tell_untaken,
        )
        self._subscribe = subscribe

    async def run(self) -> None:
        subscription = self._subscribe()
        try:
            # Subscribe before catch-up so a commit racing with startup is either
            # in the snapshot or leaves a wake hint for the next pass.
            await self.reconcile()
            while True:
                await subscription.receive()
                await self.reconcile()
        finally:
            with CancelScope(shield=True):
                await subscription.aclose()

    async def reconcile(self) -> None:
        for delivery in self._instance.state.webhooks.deliveries:
            if delivery.routed_message_id is not None:
                continue
            try:
                await self._route(delivery)
            except Exception as error:
                logger.error(
                    "Committed webhook delivery remains pending after routing "
                    "failed; received_message_id={!r} error_type={!r} error={!r}",
                    delivery.received_message_id,
                    type(error).__name__,
                    str(error),
                )

    async def _route(self, delivery: WebhookDeliveryRecord) -> None:
        committed: Message = delivery.committed_message()
        if committed.meta.name != WEBHOOK_DELIVERY_RECEIVED:
            raise ValueError("Webhook delivery projection has an unexpected Message")
        result = await self._saga.execute(self._runtime, committed)
        for failure in result.failures:
            logger.warning(
                "Committed webhook delivery had no effect; "
                "received_message_id={!r} kind={!r} reason={!r}",
                delivery.received_message_id,
                failure.kind.value,
                failure.error_type,
            )
        current = next(
            (
                item
                for item in self._instance.state.webhooks.deliveries
                if item.received_message_id == delivery.received_message_id
            ),
            None,
        )
        if current is None or current.routed_message_id is not None:
            return
        await self._instance.mark_webhook_delivery_routed(
            received_message_id=delivery.received_message_id,
            effect_count=result.submitted_effect_count,
            occurred_at=delivery.received_at,
        )


__all__ = [
    "DeferredCommittedWebhookIngressPlanner",
    "WebhookDeliverySupervisor",
    "load_committed_webhook_planner",
]
