"""Complete IM Handles from the same durable delivery their sends observe."""

from __future__ import annotations

from typing import NamedTuple

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.plugin.channel import SentMessageDelivery, SentMessageDeliveryState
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
    IMActivationDelivery,
    IMActivationIdentity,
)
from perdura.app.im_session_attachment import im_session_channel_id
from perdura.app.im_setup_conversation import (
    SetupConversationRuntime,
    bind_setup_conversation,
)
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.delivery.send_rows import (
    message_delivery,
    sends_of,
    setup_conversation,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.handle_identity import handle_public_identity
from perdura.kernel.operation.handle_terminal_command import (
    handle_completion_command,
)
from perdura.kernel.operation.outbound_rows import AwaitedPerson
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import CommandId, ContextId, OccurredAt


class _Greeted(NamedTuple):
    """An open activation whose greeting has ended, and what that needs."""

    operation: NativeOperationRecord
    identity: IMActivationIdentity
    greeting: IMActivationDelivery
    delivery: SentMessageDelivery
    target: ImDeliveryTarget | None
    # The conversation the provider's receipt names.
    receipt_conversation: str
    # The conversation the person already writes in.
    known_conversation: str


async def im_activation_completion(
    context_id: ContextId, now: OccurredAt, runtime: SetupConversationRuntime
) -> Command | None:
    """The end of one activation whose greeting was answered, None without one."""

    for greeted in await runtime.read(context_id, _greeted_activations):
        operation, identity, greeting, delivery = greeted[:4]
        delivered = delivery.state is SentMessageDeliveryState.DELIVERED
        session_id = greeting.session_id
        channel_id = greeting.channel_id
        first_message = False
        if greeting.setup_person:
            target = greeted.target
            if target is None:
                raise ValueError("Setup activation lost its prepared IM target")
            if delivered:
                if not greeted.receipt_conversation:
                    raise ValueError(
                        "Setup acknowledgement names no actual conversation"
                    )
                session_id = greeted.receipt_conversation
                channel_id = await bind_setup_conversation(
                    runtime,
                    context_id,
                    AwaitedPerson(operation.operation_id, greeting.message_id, target),
                    session_id,
                )
            elif (
                delivery.error_category
                == DeliveryErrorCategory.UNSUPPORTED_CAPABILITY.value
                and not delivery.possibly_delivered
            ):
                if not greeted.known_conversation:
                    continue
                session_id = greeted.known_conversation
                channel_id = im_session_channel_id(
                    context_id,
                    im_session_endpoint_id(
                        identity.platform, identity.name, session_id
                    ),
                )
                first_message = True
            else:
                return _unconfirmed_setup(greeted, context_id=context_id, now=now)
        attached = delivered or first_message
        result = IMActivationResult(
            status=(
                IMActivationStatus.ATTACHED_BY_FIRST_MESSAGE
                if first_message
                else IMActivationStatus.CONNECTED
                if delivered
                else IMActivationStatus.ATTACHED_VERIFICATION_FAILED
            ),
            platform=identity.platform,
            name=identity.name,
            activation_phase=IMActivationPhase.TASK_ATTACHED,
            next_action=(
                IMActivationNextAction.USE_ATTACHED_SESSION
                if attached
                else IMActivationNextAction.RETRY_VERIFICATION
            ),
            context_addressable=attached,
            attached_session_id=session_id,
            channel_id=str(channel_id),
            setup_person_conversation=greeting.setup_person_conversation,
            verification_delivered=delivered,
            verification_message_id="" if first_message else str(greeting.message_id),
            verification_error_type=delivery.error_category,
            verification_error=delivery.error_detail,
            verification_possibly_delivered=delivery.possibly_delivered,
        )
        if not attached:
            return _ended_in_error(
                greeted,
                im_activation_delivery_error(result),
                context_id=context_id,
                now=now,
            )
        return handle_completion_command(
            HandleCompletionWithResult(
                operation_id=operation.operation_id,
                identity=identity,
                operation=IMOperation.ACTIVATION.value,
                result=SyscallResult(value=result.model_dump(mode="json")),
            ),
            context_id=context_id,
            owner_run_id=operation.run_id,
            command_id=_command_id(operation),
            occurred_at=now,
        )
    return None


def _greeted_activations(rows: ContextRows) -> tuple[_Greeted, ...]:
    """Each open activation whose greeting is sent or refused by now."""

    found: list[_Greeted] = []
    for operation in rows.where(OPERATION, "open", "1"):
        if operation.request.name != IMOperation.ACTIVATION.value:
            continue
        identity = handle_public_identity(operation)
        if not isinstance(identity, IMActivationIdentity) or identity.delivery is None:
            continue
        greeting = identity.delivery
        sends = sends_of(rows, greeting.message_id)
        if not sends or not all(send.settled for send in sends):
            continue
        target = sends[0].delivery.provider_target
        if (
            len(sends) != 1
            or not isinstance(target, ImDeliveryTarget)
            or not isinstance(target.binding, PreparedAccountDeliveryBinding)
        ):
            target = None
        known = None if target is None else setup_conversation(rows, target)
        receipt = sends[0].receipt
        found.append(
            _Greeted(
                operation,
                identity,
                greeting,
                message_delivery(rows, greeting.message_id),
                target,
                "" if receipt is None else receipt.im_conversation_id,
                "" if known is None or known.session is None else known.session,
            )
        )
    return tuple(found)


def _unconfirmed_setup(
    greeted: _Greeted, *, context_id: ContextId, now: OccurredAt
) -> Command:
    delivery, identity = greeted.delivery, greeted.identity
    return _ended_in_error(
        greeted,
        SyscallError(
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
        ),
        context_id=context_id,
        now=now,
    )


def _ended_in_error(
    greeted: _Greeted, error: SyscallError, *, context_id: ContextId, now: OccurredAt
) -> Command:
    return handle_completion_command(
        HandleCompletionWithError(
            operation_id=greeted.operation.operation_id,
            identity=greeted.identity,
            operation=IMOperation.ACTIVATION.value,
            status=OperationOutcome.OUTCOME_UNKNOWN
            if greeted.delivery.possibly_delivered
            else OperationOutcome.FAILED,
            error=error,
        ),
        context_id=context_id,
        owner_run_id=greeted.operation.run_id,
        command_id=_command_id(greeted.operation),
        occurred_at=now,
    )


def _command_id(operation: NativeOperationRecord) -> CommandId:
    return CommandId(f"handle:{operation.operation_id}:delivery-terminal")


__all__ = ["im_activation_completion"]
