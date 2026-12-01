"""Agent-visible failures from the canonical object permission decision."""

from perdura.abi.execution.expected_failure import build_syscall_error
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionDisclosure,
    PermissionRequest,
    PermissionRequiredError,
    PermissionUnavailableError,
)
from perdura.primitive.identities import OperationId


def permission_failure(
    error: BaseException, *, operation_id: OperationId | None = None
) -> SyscallError | None:
    """Preserve policy classification while applying the Host's disclosure scope."""
    if not isinstance(
        error,
        PermissionRequiredError | PermissionDeniedError | PermissionUnavailableError,
    ):
        return None
    details: JsonObject = (
        {} if operation_id is None else {"operation_id": str(operation_id)}
    )
    private = error.disclosure.kind is PermissionDisclosure.MODEL_CONFIGURATION
    if private:
        details["model_id"] = error.disclosure.model_id
    else:
        details["requirements"] = [
            requirement.model_dump(mode="json") for requirement in error.requirements
        ]
    if isinstance(error, PermissionRequiredError):
        code = "object_permission_required"
        if private:
            details["request_message_ids"] = [
                str(identity) for identity in error.request_message_ids
            ]
        else:
            details["pending_approvals"] = [
                pending.model_dump(mode="json") for pending in error.pending_approvals
            ]
            details["requestable_permissions"] = [
                PermissionRequest(
                    requirements=(requirement,),
                    reason="Approval is already pending for this exact object and level",
                ).model_dump(mode="json")
                for requirement in error.requirements
            ]
    elif isinstance(error, PermissionDeniedError):
        code = "object_permission_denied"
    else:
        code = "object_permission_unavailable"
        details["unavailable_reason"] = error.reason.value
    return build_syscall_error(
        error,
        category=SyscallErrorCategory.POLICY,
        code=SyscallErrorCode(code),
        summary=str(error),
        agent_sentence=str(error),
        details=details,
    )


__all__ = ["permission_failure"]
