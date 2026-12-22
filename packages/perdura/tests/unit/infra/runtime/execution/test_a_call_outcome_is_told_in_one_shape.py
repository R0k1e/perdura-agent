"""Every ending of a call names the call, as label, outcome and cause.

The assertions are structural: the call's tool and an argument value appear in
the sentence, and two calls to one tool read differently. No wording is pinned.
"""

from __future__ import annotations

import pytest
from perdura.abi.execution.agent_failure import (
    CallOutcome,
    call_label,
    call_outcome_sentence,
    outcome_unknown_sentence,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import SyscallBudget, SyscallCeiling
from perdura.abi.plugin.permission import (
    PermissionCancelledError,
    PermissionWaitDeferredError,
)
from perdura.infra.runtime.execution import recorded_syscall_dispatcher as dispatcher
from perdura.kernel.vfs.policy.syscall_guard import KernelOperationTimeoutError
from perdura.primitive.identities import OperationId

_LABEL = call_label("wiki.read", {"page": "Alpha"}) or ""


@pytest.mark.parametrize("outcome", list(CallOutcome))
def test_every_outcome_sentence_names_its_call_and_cause(outcome: CallOutcome) -> None:
    sentence = call_outcome_sentence(_LABEL, outcome, "a cause")

    assert sentence.startswith(_LABEL)
    assert sentence.endswith(".")


def test_two_calls_to_one_tool_read_differently() -> None:
    first = outcome_unknown_sentence("wiki.read", {"page": "Alpha"})
    second = outcome_unknown_sentence("wiki.read", {"page": "Beta"})

    assert first != second
    assert "Alpha" in first and "Beta" in second


@pytest.mark.parametrize(
    ("remaining", "entered", "code"),
    [
        (100.0, True, "syscall_ceiling_expired"),
        (100.0, False, "syscall_ceiling_expired"),
        (0.5, False, "syscall_refused_before_start"),
    ],
)
def test_a_guard_expiry_names_its_call(
    remaining: float, entered: bool, code: str
) -> None:
    budget = SyscallBudget.at(LocalDeadline(remaining), SyscallCeiling.INLINE, 0.0)
    expiry = KernelOperationTimeoutError(
        "web.request", tool="web.request", budget=budget, entered=entered
    )

    error = dispatcher.syscall_guard_error(
        expiry, operation_id=OperationId("op-1"), call=_LABEL
    )

    assert error.agent_sentence.startswith(_LABEL)
    # Only a call its Step has no time left for is refused; one that waited
    # past its limit before it started reached its ceiling.
    assert error.code == code


def test_a_deferred_approval_and_an_operator_cancel_name_their_call() -> None:
    deferred = dispatcher.cancelled_authorization_error(
        PermissionWaitDeferredError(()),
        operation_id=OperationId("op-1"),
        call=_LABEL,
    )
    cancelled = dispatcher.cancelled_authorization_error(
        PermissionCancelledError(()),
        operation_id=OperationId("op-1"),
        call=_LABEL,
    )

    assert deferred.code != cancelled.code
    for error in (deferred, cancelled):
        assert error.agent_sentence.startswith(_LABEL)
    assert deferred.agent_sentence != cancelled.agent_sentence


@pytest.mark.parametrize(
    "outcome",
    [
        CallOutcome.FAILED,
        CallOutcome.REFUSED,
        CallOutcome.CANCELLED,
        CallOutcome.NOT_STARTED,
        CallOutcome.OUTCOME_UNKNOWN,
    ],
)
def test_a_cause_that_is_a_sentence_stays_a_sentence_of_its_own(
    outcome: CallOutcome,
) -> None:
    sentence = call_outcome_sentence(_LABEL, outcome, "This workspace is read-only.")

    assert "This workspace is read-only." in sentence
    assert ": This workspace" not in sentence
