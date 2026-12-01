"""A return that was not taken is read from its typed field, never its wording."""

import pytest
from perdura.abi.execution.canonical_code import ReturnNotTakenReason
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.kernel.execution.models import ErrorCategory, StepError
from perdura.kernel.execution.return_not_taken import (
    is_return_not_taken,
    return_not_taken_summary,
)


def _error(*, summary: str, return_not_taken: bool) -> StepError:
    return StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary=summary),
        location="agent_code:3",
        agent_sentence=summary,
        expected=True,
        return_not_taken=return_not_taken,
    )


@pytest.mark.parametrize("reason", tuple(ReturnNotTakenReason))
def test_a_return_marked_not_taken_is_recognised(reason: ReturnNotTakenReason) -> None:
    summary = return_not_taken_summary(3, reason)

    assert is_return_not_taken(_error(summary=summary, return_not_taken=True))


def test_the_same_wording_without_the_mark_is_not() -> None:
    summary = return_not_taken_summary(3, ReturnNotTakenReason.UNREAD_OUTPUT)

    assert not is_return_not_taken(_error(summary=summary, return_not_taken=False))
