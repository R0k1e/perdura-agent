"""Prepare actual effective packages before invoking the sole Context writer."""

from collections.abc import Callable
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import outside_the_syscall_ceiling
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.refused_inputs import RefusedInputKind, RefusedInputs
from perdura.kernel.communication.channel_rows import endpoint_row, is_member
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.context.flag_rows import ARRIVING, Arriving
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.delivery.send_rows import sends_of
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.handle_identity import handle_public_identity
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import OperationEnd, RecordOperation
from perdura.primitive.identities import CommandId, ContextId, MessageId, OperationId


class ContextCommandActorPort(ContextReads, Protocol):
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...
    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class ContextWorkPort(Protocol):
    async def require_workable_held(
        self, context_id: ContextId, arriving: Arriving
    ) -> bool: ...


class ContextCommandAdmission:
    def __init__(
        self,
        *,
        actors: ContextCommandActorPort,
        coordinator: ContextAdmissionCoordinator,
        work: ContextWorkPort,
        refused_inputs: RefusedInputs | None = None,
    ) -> None:
        self._refused_inputs = refused_inputs
        self._actors = actors
        self._coordinator = coordinator
        self._work = work

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        async with self._coordinator.hold():
            return await self.submit_held(context_id, command, deadline=deadline)

    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        self._coordinator.require_held()
        await self.require_workable_held(context_id, command)
        return await self._actors.submit(context_id, command, deadline=deadline)

    async def require_workable_held(
        self, context_id: ContextId, command: Command
    ) -> None:
        """Refuse an input nobody could answer because a row it needs is damaged.

        Raises ``ContextRuntimeUnavailableError`` before anything is stored. A
        Command that was committed before keeps its receipt.
        """

        if not isinstance(command.data, ARRIVING):
            return
        with outside_the_syscall_ceiling():
            try:
                checked = await self._work.require_workable_held(
                    context_id, command.data
                )
            except ContextRuntimeUnavailableError:
                if (
                    await self._actors.read_command_receipt(
                        context_id, command.command_id
                    )
                    is None
                ):
                    raise
            else:
                if checked and self._refused_inputs is not None:
                    self._refused_inputs.works(context_id)

    def cannot_answer(
        self, context_id: ContextId, error: ContextRuntimeUnavailableError
    ) -> None:
        """State that what a Context has taken in waits, and which row it waits for."""

        if self._refused_inputs is not None:
            self._refused_inputs.refused(
                context_id,
                RefusedInputKind.WAITING,
                "What an Agent was told waits, and nothing answers it yet.",
                error,
            )

    async def submit_if_operation_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None:
        """Settle a Handle only if cancellation has not already won admission."""
        recorded = command.data
        if (
            not isinstance(recorded, RecordOperation)
            or not isinstance(recorded.end, OperationEnd)
            or recorded.operation_id != operation_id
        ):
            raise ValueError(
                "Conditional settlement requires this exact Handle completion"
            )
        async with self._coordinator.hold():
            with outside_the_syscall_ceiling():
                operation, greeted = await self._actors.read(
                    context_id, lambda rows: _with_greeting(rows, operation_id)
                )
            if operation.context_id != context_id:
                raise ValueError("Conditional settlement names another Context")
            if not greeted:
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
        async with self._coordinator.held():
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
        data = command.data
        if not isinstance(data, PostCommunicationMessage):
            raise ValueError("Conditional IM ingress requires its canonical Message")
        with outside_the_syscall_ceiling():
            pending = await self._actors.read(
                context_id, _awaits_first_message(context_id, operation_id, data)
            )
        if not pending:
            return None
        return await self.submit_held(context_id, command, deadline=deadline)


def _operation(rows: RowReader, operation_id: OperationId) -> NativeOperationRecord:
    operation = rows.get(OPERATION, str(operation_id))
    if operation is None:
        raise LookupError(f"Operation not found: {operation_id}")
    return operation


def _with_greeting(
    rows: RowReader, operation_id: OperationId
) -> tuple[NativeOperationRecord, bool]:
    """A call, and whether it is an activation whose posted greeting ends it."""

    operation = _operation(rows, operation_id)
    if operation.request.name != IMOperation.ACTIVATION.value:
        return operation, False
    identity = handle_public_identity(operation)
    return operation, (
        isinstance(identity, IMActivationIdentity)
        and identity.delivery is not None
        and bool(sends_of(rows, identity.delivery.message_id))
    )


def _awaits_first_message(
    context_id: ContextId, operation_id: OperationId, data: PostCommunicationMessage
) -> Callable[[RowReader], bool]:
    """Whether this activation still waits, and the Message is for it."""

    def awaits(rows: RowReader) -> bool:
        operation = _operation(rows, operation_id)
        identity = handle_public_identity(operation)
        if (
            operation.context_id != context_id
            or operation.request.name != IMOperation.ACTIVATION.value
            or not isinstance(identity, IMActivationIdentity)
            or identity.delivery is None
        ):
            raise ValueError(
                "Conditional IM ingress requires its exact activation owner"
            )
        if operation.outcome is not None:
            return False
        descriptor = endpoint_row(
            rows, data.message.sender_endpoint_id
        ).endpoint.descriptor
        greeting = next(iter(sends_of(rows, identity.delivery.message_id)), None)
        target = None if greeting is None else greeting.delivery.provider_target
        if (
            not isinstance(descriptor, ImEndpointDescriptor)
            or descriptor.session is None
            or (descriptor.platform, descriptor.connection)
            != (identity.platform, identity.name)
            or not isinstance(target, ImDeliveryTarget)
            or not isinstance(target.binding, PreparedAccountDeliveryBinding)
            or descriptor.setup_account != target.binding.account
            or not is_member(
                rows, data.message.channel_id, data.message.sender_endpoint_id
            )
            or not (
                identity.delivery.channel_id == str(data.message.channel_id)
                or (
                    identity.delivery.setup_person
                    and identity.delivery.setup_person == descriptor.setup_person
                )
            )
        ):
            raise ValueError(
                "Conditional IM ingress differs from its authorized binding"
            )
        return True

    return awaits
