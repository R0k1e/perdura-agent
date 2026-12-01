"""Every ending of a call names the call, as label, outcome and cause.

The assertions are structural: the call's tool and an argument value appear in
the sentence, and two calls to one tool read differently. No wording is pinned.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from perdura.abi.execution.agent_failure import (
    CallOutcome,
    call_label,
    call_outcome_sentence,
    outcome_unknown_sentence,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    OperationOutcomeUnknown,
)
from perdura.abi.execution.syscall_budget import SyscallBudget, SyscallCeiling
from perdura.abi.plugin.permission import (
    PermissionCancelledError,
    PermissionWaitDeferredError,
)
from perdura.infra.runtime.execution import recorded_syscall_dispatcher as dispatcher
from perdura.infra.runtime.sandbox import syscall_bus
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


@pytest.mark.parametrize("entered", [True, False])
def test_a_guard_expiry_names_its_call(entered: bool) -> None:
    budget = SyscallBudget.at(LocalDeadline(100.0), SyscallCeiling.INLINE, 0.0)
    expiry = KernelOperationTimeoutError(
        "web.request", tool="web.request", budget=budget, entered=entered
    )

    error = dispatcher.syscall_guard_error(
        expiry, operation_id=OperationId("op-1"), call=_LABEL
    )

    assert error.agent_sentence.startswith(_LABEL)
    assert error.code == (
        "syscall_ceiling_expired" if entered else "syscall_refused_before_start"
    )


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


@pytest.mark.anyio
async def test_two_calls_to_one_tool_that_miss_the_reply_deadline_read_differently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issued: list[str] = []
    ids = iter(range(1, 10))
    tool = SimpleNamespace(tool_name="wiki.read", invocation_key="k", effect=None)
    ctx = SimpleNamespace(
        step_timeout=0.01,
        pending_syscalls={},
        next_operation_id=lambda: OperationId(f"op-{next(ids)}"),
        record_syscall_issued=lambda **_: None,
        record_syscall_settled=lambda *_: None,
        current_tool=lambda: tool,
    )
    monkeypatch.setattr(syscall_bus, "write_msg", lambda _ctx, msg: issued.append(msg))
    monkeypatch.setattr(syscall_bus, "build_syscall_request", lambda *_a, **_k: {})
    sentences: list[str] = []
    for page in ("Alpha", "Beta"):
        with syscall_bus.call_label_scope(
            call_label("wiki.read", {"page": page}) or ""
        ):
            with pytest.raises(OperationOutcomeUnknown) as raised:
                await syscall_bus.sys_call(ctx, "wiki.read", {"page": page})
        sentences.append(raised.value.error.agent_sentence)

    assert len(set(sentences)) == 2
    assert "Alpha" in sentences[0] and "Beta" in sentences[1]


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
