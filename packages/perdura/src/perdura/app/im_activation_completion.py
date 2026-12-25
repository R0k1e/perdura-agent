"""Complete IM Handles from the same durable delivery their sends observe."""

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.plugin.channel import SentMessageDeliveryState
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    IMActivationNextAction,
    IMActivationPhase,
    IMActivationResult,
    IMActivationStatus,
)
from perdura.abi.plugin.im_activation_error import im_activation_delivery_error
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandleCompletionWithResult,
    IMActivationIdentity,
)
from perdura.app.im_session_attachment import im_session_channel_id
from perdura.app.im_setup_conversation import (
    SetupConversationRuntime,
    bind_setup_conversation,
)
from perdura.app.interaction_use_cases import sent_message_delivery
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.sends import sends_of
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.handle_terminal_command import (
    handle_completion_command,
    handle_public_identity,
)
from perdura.kernel.operation.records import NativeOperationState
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import CommandId, OccurredAt


def has_im_activation_delivery(state: ContextState, operation: OperationRecord) -> bool:
    """Prove restart ownership from the exact canonical greeting, not a task."""
    if operation.request.name != IMOperation.ACTIVATION.value:
        return False
    identity = handle_public_identity(operation)
    if not isinstance(identity, IMActivationIdentity) or identity.delivery is None:
        return False
    return bool(sends_of(state.current_operations, identity.delivery.message_id))


def waiting_im_activations(
    operations: NativeOperationState,
) -> tuple[OperationRecord, ...]:
    """The IM activations that have not ended."""

    return _WAITING.of(
        operations,
        lambda: tuple(
            operation
            for operation in operations.operations
            if operation.outcome is None
            and operation.request.name == IMOperation.ACTIVATION.value
        ),
    )


_WAITING: DerivedIndex[NativeOperationState, tuple[OperationRecord, ...]] = (
    DerivedIndex()
)


async def im_activation_completion(
    state: ContextState, now: OccurredAt, runtime: SetupConversationRuntime
) -> Command | None:
    """Return one terminal transition; the delivery observer serializes catch-up."""
    for operation in waiting_im_activations(state.operations):
        if not has_im_activation_delivery(state, operation):
            continue
        identity = handle_public_identity(operation)
        if not isinstance(identity, IMActivationIdentity) or identity.delivery is None:
            raise ValueError("IM delivery proof lost its activation identity")
        correlation = identity.delivery
        delivery = sent_message_delivery(state, correlation.message_id)
        if delivery.state is SentMessageDeliveryState.PENDING:
            continue
        delivered = delivery.state is SentMessageDeliveryState.DELIVERED
        session_id = correlation.session_id
        channel_id = correlation.channel_id
        first_message = False
        if correlation.setup_person:
            (send,) = sends_of(state.current_operations, correlation.message_id)
            target = send.delivery.provider_target
            if not isinstance(target, ImDeliveryTarget) or not isinstance(
                target.binding, PreparedAccountDeliveryBinding
            ):
                raise ValueError("Setup activation lost its prepared IM target")
            if delivered:
                receipt = send.receipt
                if receipt is None or not receipt.im_conversation_id:
                    raise ValueError(
                        "Setup acknowledgement names no actual conversation"
                    )
                session_id = receipt.im_conversation_id
                channel_id = await bind_setup_conversation(
                    runtime, state, operation, target, session_id
                )
            elif (
                delivery.error_category
                == DeliveryErrorCategory.UNSUPPORTED_CAPABILITY.value
                and not delivery.possibly_delivered
            ):
                bound = next(
                    (
                        descriptor
                        for row in state.communication.endpoints
                        if isinstance(
                            (descriptor := row.endpoint.descriptor),
                            ImEndpointDescriptor,
                        )
                        and descriptor.session is not None
                        and descriptor.setup_person == correlation.setup_person
                        and descriptor.setup_account is not None
                        and descriptor.setup_account == target.binding.account
                    ),
                    None,
                )
                if bound is None or bound.session is None:
                    continue
                session_id = bound.session
                channel_id = im_session_channel_id(
                    state.record.context_id,
                    im_session_endpoint_id(
                        identity.platform, identity.name, session_id
                    ),
                )
                first_message = True
            else:
                error = SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("im_setup_confirmation_failed"),
                    developer=DeveloperDiagnostic(summary=delivery.error_detail),
                    agent_sentence=stated_text_sentence(
                        None,
                        delivery.error_detail,
                        FailureClause.DID_NOT_COMPLETE,
                        subject="The IM confirmation send",
                    ),
                    details={
                        "platform": identity.platform,
                        "name": identity.name,
                        **delivery.model_dump(mode="json"),
                    },
                )
                return handle_completion_command(
                    HandleCompletionWithError(
                        operation_id=operation.operation_id,
                        identity=identity,
                        operation=IMOperation.ACTIVATION.value,
                        status=OperationOutcome.OUTCOME_UNKNOWN
                        if delivery.possibly_delivered
                        else OperationOutcome.FAILED,
                        error=error,
                    ),
                    context_id=state.record.context_id,
                    owner_run_id=operation.run_id,
                    command_id=CommandId(
                        f"handle:{operation.operation_id}:delivery-terminal"
                    ),
                    occurred_at=now,
                )
        result = IMActivationResult(
            status=(
                IMActivationStatus.ATTACHED_BY_FIRST_MESSAGE
                if first_message
                else IMActivationStatus.CONNECTED
                if delivered or first_message
                else IMActivationStatus.ATTACHED_VERIFICATION_FAILED
            ),
            platform=identity.platform,
            name=identity.name,
            activation_phase=IMActivationPhase.TASK_ATTACHED,
            next_action=(
                IMActivationNextAction.USE_ATTACHED_SESSION
                if delivered or first_message
                else IMActivationNextAction.RETRY_VERIFICATION
            ),
            context_addressable=delivered or first_message,
            attached_session_id=session_id,
            channel_id=str(channel_id),
            setup_person_conversation=correlation.setup_person_conversation,
            verification_delivered=delivered,
            verification_message_id=""
            if first_message
            else str(correlation.message_id),
            verification_error_type=delivery.error_category,
            verification_error=delivery.error_detail,
            verification_possibly_delivered=delivery.possibly_delivered,
        )
        completion = (
            HandleCompletionWithResult(
                operation_id=operation.operation_id,
                identity=identity,
                operation=IMOperation.ACTIVATION.value,
                result=SyscallResult(value=result.model_dump(mode="json")),
            )
            if delivered or first_message
            else HandleCompletionWithError(
                operation_id=operation.operation_id,
                identity=identity,
                operation=IMOperation.ACTIVATION.value,
                status=(
                    OperationOutcome.OUTCOME_UNKNOWN
                    if delivery.possibly_delivered
                    else OperationOutcome.FAILED
                ),
                error=im_activation_delivery_error(result),
            )
        )
        return handle_completion_command(
            completion,
            context_id=state.record.context_id,
            owner_run_id=operation.run_id,
            command_id=CommandId(f"handle:{operation.operation_id}:delivery-terminal"),
            occurred_at=now,
        )
    return None
