"""A Context's committed goal outcome settles its creator's result operation."""

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.tool.handle_ready import ContextGoalIdentity, HandleReady
from perdura.kernel.context.goal import (
    ContextGoalFailed,
    ContextGoalOutcome,
    ContextGoalReturned,
    ContextGoalSignature,
)
from perdura.kernel.context.goal_status import goal_failure_code
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.operation.handle_terminal_command import terminal_syscall_command
from perdura.kernel.syscall.commands import RESTATE_HANDLE_READY, RestateHandleReady
from perdura.primitive.identities import CommandId, ContextId, MessageId, OccurredAt


def context_goal_terminal(
    outcome: ContextGoalOutcome,
) -> tuple[OperationOutcome, SyscallResult | SyscallError, str | None]:
    """The creator's result for one committed goal outcome.

    Settling the creator's result operation and reading a child's current
    outcome after it reopened both state the outcome through this one mapping.
    """

    if isinstance(outcome, ContextGoalReturned):
        return (
            OperationOutcome.SUCCEEDED,
            SyscallResult(
                value=outcome.value.model_dump(mode="json")
                if outcome.value is not None
                else None
            ),
            None,
        )
    if isinstance(outcome, ContextGoalFailed):
        summary = outcome.error.agent_sentence
        return (
            OperationOutcome.FAILED,
            SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode(goal_failure_code(outcome.origin)),
                developer=outcome.error.developer,
                agent_sentence=summary,
                details=outcome.error.model_dump(mode="json"),
            ),
            summary,
        )
    raise ValueError("Context goal completion requires a committed outcome")


def plan_context_goal_completion(
    context_id: ContextId,
    signature: ContextGoalSignature,
    outcome: ContextGoalOutcome,
    operation: OperationRecord,
) -> Command:
    status, payload, summary = context_goal_terminal(outcome)
    return terminal_syscall_command(
        operation_id=operation.operation_id,
        status=status,
        terminal_payload=payload,
        ready=_creator_readiness(context_id, signature, operation, status, summary),
        command_id=_completion_command_id(operation, outcome.message_id),
        occurred_at=outcome.occurred_at,
    )


def plan_context_goal_restatement(
    context_id: ContextId,
    signature: ContextGoalSignature,
    outcome: ContextGoalOutcome,
    operation: OperationRecord,
) -> Command | None:
    """The creator's readiness for a goal outcome after its result settled.

    The result Operation settles once, at the first outcome. A child that
    reopened and settled again tells its creator through the same readiness,
    stating the newer outcome; the outcome that settled the Operation is
    already told, so it plans nothing.
    """

    if operation.outcome is None:
        raise ValueError("A goal restatement requires the settled creator operation")
    if operation.terminal_message_id == derive_message_id(
        _completion_command_id(operation, outcome.message_id), 0
    ):
        return None
    status, _, summary = context_goal_terminal(outcome)
    command_id = _restatement_command_id(operation, outcome.message_id)
    return Command(
        command_id=command_id,
        name=RESTATE_HANDLE_READY,
        data=RestateHandleReady(
            ready=_creator_readiness(context_id, signature, operation, status, summary),
            message_id=derive_message_id(command_id, 0),
            occurred_at=outcome.occurred_at,
        ),
    )


def _restatement_command_id(
    operation: OperationRecord, outcome_message_id: MessageId
) -> CommandId:
    return CommandId(
        derive_intent_digest(
            "context.goal.restatement",
            str(operation.operation_id),
            str(outcome_message_id),
        )
    )


def context_goal_readiness_message_id(
    operation: OperationRecord, outcome_message_id: MessageId
) -> MessageId:
    """The readiness that states this exact goal outcome, before or after delivery."""
    completion = _completion_command_id(operation, outcome_message_id)
    if operation.outcome is None or operation.terminal_message_id == derive_message_id(
        completion, 0
    ):
        return derive_message_id(completion, 1)
    return derive_message_id(_restatement_command_id(operation, outcome_message_id), 0)


def _creator_readiness(
    context_id: ContextId,
    signature: ContextGoalSignature,
    operation: OperationRecord,
    status: OperationOutcome,
    summary: str | None,
) -> HandleReady:
    creator = signature.creator
    if (
        creator is None
        or operation.run_id is None
        or (operation.context_id, operation.run_id, operation.operation_id)
        != (creator.context_id, creator.execution_id, creator.operation_id)
    ):
        raise ValueError(
            "Context goal completion must settle its exact creator operation"
        )
    return HandleReady(
        operation_id=operation.operation_id,
        context_id=operation.context_id,
        owner_run_id=operation.run_id,
        identity=ContextGoalIdentity(context_id=context_id),
        operation=operation.request.name,
        status=status,
        error_summary=summary,
    )


def _completion_command_id(
    operation: OperationRecord, outcome_message_id: MessageId
) -> CommandId:
    return CommandId(
        derive_intent_digest(
            "context.goal.completion",
            str(operation.operation_id),
            str(outcome_message_id),
        )
    )


CONTEXT_CLOSED_CODE = "context_closed"


def plan_context_closed_completion(
    context_id: ContextId,
    signature: ContextGoalSignature,
    operation: OperationRecord,
    *,
    closed_revision: int,
    occurred_at: OccurredAt,
) -> Command:
    """Release the creator's result read of a Context closed before any outcome.

    Someone else closed it; its creator's result read raises the closed fact
    instead of waiting for an outcome that can no longer come.
    """

    creator = signature.creator
    if (
        creator is None
        or operation.run_id is None
        or (operation.context_id, operation.run_id, operation.operation_id)
        != (creator.context_id, creator.execution_id, creator.operation_id)
    ):
        raise ValueError(
            "Context closed completion must settle its exact creator operation"
        )
    summary = "The Agent was closed before its goal had an outcome"
    status = OperationOutcome.FAILED
    return terminal_syscall_command(
        operation_id=operation.operation_id,
        status=status,
        terminal_payload=SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode(CONTEXT_CLOSED_CODE),
            developer=DeveloperDiagnostic(summary=summary),
            agent_sentence=f"{summary}.",
            details={"context_id": str(context_id)},
        ),
        ready=HandleReady(
            operation_id=operation.operation_id,
            context_id=operation.context_id,
            owner_run_id=operation.run_id,
            identity=ContextGoalIdentity(context_id=context_id),
            operation=operation.request.name,
            status=status,
            error_summary=summary,
        ),
        command_id=CommandId(
            derive_intent_digest(
                "context.goal.closed",
                str(operation.operation_id),
                str(closed_revision),
            )
        ),
        occurred_at=occurred_at,
    )
