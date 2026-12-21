"""Admit an inbound webhook address through the canonical Network policy."""

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.plugin.host_egress import http_destination
from perdura.abi.plugin.network_permission import (
    NetworkPermissionAdmission,
    network_endpoint_requirement,
)
from perdura.abi.plugin.permission import (
    NetworkNamespace,
    PermissionLevel,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import RunActivation
from perdura.primitive.identities import StepId


class WebhookExecutionAccess(Protocol):
    async def snapshot(self, caller: ContextCaller) -> ContextState: ...


@dataclass(frozen=True)
class RunWebhookNetworkAdmission:
    caller: ContextCaller
    step_id: StepId
    activation: RunActivation
    access: WebhookExecutionAccess
    coordinator: ContextAdmissionCoordinator
    network_admission: NetworkPermissionAdmission

    async def admit_held(self, public_base_url: str, *, reason: str) -> None:
        self.coordinator.require_held()
        invocation = self.activation.run.invocation
        if self.caller.run_id is None or (
            self.caller.context_id,
            self.caller.run_id,
        ) != (invocation.context_id, invocation.run_id):
            raise PermissionError("Webhook admission belongs to another Run")
        state = await self.access.snapshot(self.caller)
        run = state.run(self.caller.run_id)
        step = state.active_step(self.caller.run_id)
        source = state.operations.require(self.caller.operation_id)
        if (
            run.attempt != self.activation.attempt
            or run.configuration != self.activation.run.configuration
            or step is None
            or step.step_id != self.step_id
            or state.operations.origin_step_id(source) != self.step_id
            or (source.context_id, source.run_id)
            != (invocation.context_id, invocation.run_id)
        ):
            raise PermissionError("Webhook admission requires its admitted active Step")

        await self.network_admission.require_permissions(
            (
                network_endpoint_requirement(
                    http_destination(public_base_url),
                    instance_id=LOCAL_INSTANCE_ID,
                    namespace=NetworkNamespace.HOST,
                    level=PermissionLevel.READ_WRITE,
                ),
            ),
            reason=reason,
        )
