"""One caller-visible failure for an IM confirmation delivery."""

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.gateway import IMActivationResult


def im_activation_delivery_error(result: IMActivationResult) -> SyscallError:
    """Preserve the real transport evidence without guessing user-first support."""
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("im_confirmation_delivery_failed"),
        developer=DeveloperDiagnostic(summary=result.verification_error),
        agent_sentence=stated_text_sentence(
            None,
            result.verification_error,
            FailureClause.DID_NOT_COMPLETE,
            subject="The IM confirmation send",
        ),
        details=result.model_dump(mode="json"),
    )
