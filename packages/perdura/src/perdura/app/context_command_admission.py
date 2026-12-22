"""Prepare actual effective packages before invoking the sole Context writer."""

from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import outside_the_syscall_ceiling
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_transport_preparation import ContextTransportPreparation
from perdura.app.im_activation_completion import has_im_activation_delivery
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.commands import (
    FireDeliveryRetry,
    RecordDeliveryOutcome,
    StartDeliveryAttempt,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.kernel.operation.handle_terminal_command import (
    handle_completion_ready,
    handle_public_identity,
    terminal_syscall_payload,
)
from perdura.primitive.identities import CommandId, ContextId, MessageId, OperationId


class ContextCommandActorPort(Protocol):
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...
    async def snapshot(self, context_id: ContextId) -> ContextState: ...
    async def current(self, context_id: ContextId) -> ContextState: ...
    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class ContextCommandAdmission:
    def __init__(
        self,
        *,
        actors: ContextCommandActorPort,
        coordinator: ContextAdmissionCoordinator,
        transports: ContextTransportPreparation,
    ) -> None:
        self._actors = actors
        self._coordinator = coordinator
        self._transports = transports

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        async with self._coordinator.hold():
            return await self.submit_held(context_id, command, deadline=deadline)

    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        self._coordinator.require_held()
        # Durable receipt reads and recovering the owner are runtime admission.
        with outside_the_syscall_ceiling():
            receipt = await self._actors.read_command_receipt(
                context_id, command.command_id
            )
        if receipt is None:
            with outside_the_syscall_ceiling():
                current = await self._actors.snapshot(context_id)
            if isinstance(
                command.data,
                (StartDeliveryAttempt, RecordDeliveryOutcome, FireDeliveryRetry),
            ):
                target = current.delivery.require(
                    command.data.delivery_id
                ).provider_target
                await self._transports.prepare_held(current, target)
        return await self._actors.submit(context_id, command, deadline=deadline)

    async def submit_if_operation_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None:
        """Settle a Handle only if cancellation has not already won admission."""
        terminal = terminal_syscall_payload(command)
        if terminal.operation_id != operation_id:
            raise ValueError(
                "Conditional settlement requires this exact Handle completion"
            )
        async with self._coordinator.hold():
            with outside_the_syscall_ceiling():
                current = await self._actors.snapshot(context_id)
            operation = current.operations.require(operation_id)
            if operation.context_id != context_id:
                raise ValueError("Conditional settlement names another Context")
            if operation.run_id is None:
                matches = terminal.visible_name is None and has_im_activation_delivery(
                    current, operation
                )
            else:
                ready = handle_completion_ready(command)
                matches = (
                    ready.context_id == context_id
                    and operation.run_id == ready.owner_run_id
                    and operation.request.name == ready.operation
                    and handle_public_identity(operation) == ready.identity
                )
            if not matches:
                raise ValueError(
                    "Conditional settlement differs from its recorded Handle owner"
                )
            if operation.outcome is not None:
                return None
            return await self.submit_held(context_id, command, deadline=deadline)

    async def submit_im_discovery_if_activation_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None:
        """Serialize one first-message injection against its activation cancellation."""
        if command.name != POST_MESSAGE or not isinstance(
            command.data, PostCommunicationMessage
        ):
            raise ValueError("Conditional IM ingress requires its canonical Message")
        if self._coordinator.held_by_current_task():
            return await self._submit_im_discovery_held(
                context_id, operation_id, command, deadline=deadline
            )
        async with self._coordinator.hold():
            return await self._submit_im_discovery_held(
                context_id, operation_id, command, deadline=deadline
            )

    async def _submit_im_discovery_held(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None:
        self._coordinator.require_held()
        with outside_the_syscall_ceiling():
            current = await self._actors.snapshot(context_id)
        operation = current.operations.require(operation_id)
        identity = handle_public_identity(operation)
        data = command.data
        if (
            operation.context_id != context_id
            or operation.request.name != IMOperation.ACTIVATION.value
            or not isinstance(identity, IMActivationIdentity)
            or identity.delivery is None
            or not isinstance(data, PostCommunicationMessage)
        ):
            raise ValueError(
                "Conditional IM ingress requires its exact activation owner"
            )
        if operation.outcome is not None:
            return None
        endpoint = current.communication.endpoint(data.sender_endpoint_id).endpoint
        descriptor = endpoint.descriptor
        delivery = next(
            (
                record
                for record in current.delivery.deliveries
                if record.message_id == identity.delivery.message_id
            ),
            None,
        )
        if (
            not isinstance(descriptor, ImEndpointDescriptor)
            or descriptor.session is None
            or (descriptor.platform, descriptor.connection)
            != (identity.platform, identity.name)
            or delivery is None
            or not isinstance(delivery.provider_target, ImDeliveryTarget)
            or not isinstance(
                delivery.provider_target.binding, PreparedAccountDeliveryBinding
            )
            or descriptor.setup_account != delivery.provider_target.binding.account
            or not current.communication.is_member(
                data.channel_id, data.sender_endpoint_id
            )
            or not (
                identity.delivery.channel_id == str(data.channel_id)
                or (
                    identity.delivery.setup_person
                    and identity.delivery.setup_person == descriptor.setup_person
                )
            )
        ):
            raise ValueError(
                "Conditional IM ingress differs from its authorized binding"
            )
        return await self.submit_held(context_id, command, deadline=deadline)
