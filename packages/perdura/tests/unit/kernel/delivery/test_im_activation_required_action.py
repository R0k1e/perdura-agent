"""Only an unresolved, definite bot-first limitation requests a first message."""

from pathlib import Path

import pytest
from helpers.im_setup_ingress import SetupIngressRuntime, waiting_setup
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.tool.handle_ready import HandleCompletionWithError
from perdura.app.im_setup_conversation import bind_setup_conversation
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.commands import (
    FailedDeliveryOutcome,
    RecordDeliveryOutcome,
    StartDeliveryAttempt,
)
from perdura.kernel.delivery.definitions import (
    decide_record_outcome_batch,
    decide_start_attempt_batch,
)
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED
from perdura.kernel.delivery.models import DeliveryError
from perdura.kernel.delivery.transform import project_delivery_failure
from perdura.kernel.execution.agent_projection import im_activation_user_action_bindings
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.operation.handle_terminal_command import (
    handle_completion_command,
    handle_public_identity,
)
from perdura.primitive.identities import CommandId, MessageId, OccurredAt


def _apply_delivery_messages(
    boundary: NativeRunOperationBoundary, messages: tuple[Message, ...]
) -> None:
    """This fixture installs its explicit provider policy at the decision boundary."""
    definitions = context_message_definitions()
    for message in messages:
        definition = next(
            item for item in definitions if item.name == message.meta.name
        )
        state = definition.reducer(boundary.state, message)
        assert isinstance(state, ContextState)
        boundary.state = state
        boundary.family.messages.append(message)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("category", "possibly_delivered", "cancelled", "first_message", "requires_action"),
    [
        (DeliveryErrorCategory.UNSUPPORTED_CAPABILITY, False, False, False, True),
        (DeliveryErrorCategory.UNSUPPORTED_CAPABILITY, True, False, False, False),
        (DeliveryErrorCategory.PROVIDER_REJECTION, False, False, False, False),
        (DeliveryErrorCategory.TIMEOUT, True, False, False, False),
        (DeliveryErrorCategory.UNSUPPORTED_CAPABILITY, False, True, False, False),
        (DeliveryErrorCategory.UNSUPPORTED_CAPABILITY, False, False, True, False),
    ],
)
async def test_a_delivery_notice_requests_only_a_still_necessary_first_message(
    tmp_path: Path,
    category: DeliveryErrorCategory,
    possibly_delivered: bool,
    cancelled: bool,
    first_message: bool,
    requires_action: bool,
) -> None:
    boundary, _ingress, profile = await waiting_setup(tmp_path)
    (delivery,) = boundary.state.delivery.deliveries
    policy = DeliveryPolicy(timeout_seconds=5, max_attempts=1, backoff_seconds=())
    _apply_delivery_messages(
        boundary,
        decide_start_attempt_batch(
            StartDeliveryAttempt(
                delivery_id=delivery.delivery_id,
                attempt=AttemptOrdinal(1),
                message_id=MessageId("attempted"),
                occurred_at=OccurredAt(20),
            ),
            boundary.state.delivery,
            boundary.state.schedules,
            policy,
        ),
    )
    _apply_delivery_messages(
        boundary,
        decide_record_outcome_batch(
            RecordDeliveryOutcome(
                delivery_id=delivery.delivery_id,
                attempt=AttemptOrdinal(1),
                outcome=FailedDeliveryOutcome(
                    error=DeliveryError(
                        category=category,
                        detail="Synthetic provider outcome",
                        possibly_delivered=possibly_delivered,
                    )
                ),
                port_supports_idempotency=False,
                outcome_message_id=MessageId("failed"),
                companion_message_id=MessageId("abandoned"),
                retry_schedule_id=None,
                occurred_at=OccurredAt(21),
            ),
            boundary.state.delivery,
            boundary.state.schedules,
            policy,
        ),
    )
    if cancelled:
        (activation,) = (
            operation
            for operation in boundary.state.operations.operations
            if operation.request.name == "im.activation"
        )
        identity = handle_public_identity(activation)
        assert identity is not None and activation.run_id is not None
        await boundary.family.submit(
            handle_completion_command(
                HandleCompletionWithError(
                    operation_id=activation.operation_id,
                    identity=identity,
                    operation="im.activation",
                    status=OperationOutcome.CANCELLED,
                    error=SyscallError(
                        category=SyscallErrorCategory.EXTERNAL,
                        code=SyscallErrorCode("im_cancelled"),
                        developer=DeveloperDiagnostic(summary="Synthetic cancellation"),
                        agent_sentence=stated_text_sentence(
                            None,
                            "Synthetic cancellation",
                            FailureClause.DID_NOT_COMPLETE,
                            subject="This call",
                        ),
                        details={},
                    ),
                ),
                context_id=activation.context_id,
                owner_run_id=activation.run_id,
                command_id=CommandId("cancelled"),
                occurred_at=OccurredAt(22),
            )
        )
    if first_message:
        target = delivery.provider_target
        assert isinstance(target, ImDeliveryTarget)
        assert isinstance(target.binding, PreparedAccountDeliveryBinding)
        (activation,) = (
            operation
            for operation in boundary.state.operations.operations
            if operation.request.name == "im.activation"
        )
        await bind_setup_conversation(
            SetupIngressRuntime(boundary),
            boundary.state,
            activation,
            target,
            "actual-conversation",
        )
    (notice,) = (
        message
        for message in boundary.family.messages
        if message.meta.name == DELIVERY_ABANDONED
    )
    bindings = im_activation_user_action_bindings(boundary.state, (notice,))
    visible = project_delivery_failure(
        notice, AgentViewContext(im_activation_user_actions=bindings)
    )
    assert ("activation" in visible.data) is requires_action
    if requires_action:
        assert visible.data["activation"] == {
            "platform": profile.platform,
            "name": profile.connection_name,
            "reason": "bot_first_unavailable",
            "required_user_action": "send_first_message",
        }
        (activation,) = (
            operation
            for operation in boundary.state.operations.operations
            if operation.request.name == "im.activation"
        )
        assert activation.outcome is None
