"""The one table that decides whether an Inbox input wakes the model.

Every reason the model wakes is an Inbox input. A fact is consumed once, in a
fixed order: a live coroutine awaiting it, then a matching subscription, then
this table. A CodeRun settlement that already answered an inference inline
was consumed by that inference and is never an Inbox input.

Only the Inbox applies this table to a Context's state
(`perdura.kernel.inbox.wakes`); a CodeRun's settlement records its row when
it settles.
"""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.syscall import OperationOutcomeCertainty
from perdura.kernel.context.code_run_state import (
    CodeRunOperationSummary,
    CodeRunOrigin,
    CodeRunOutcome,
    CodeRunSubmission,
)


class InboxInputKind(StrEnum):
    """The typed inputs that can reach the model."""

    MESSAGE = "message"
    CODE_RUN_SETTLED = "code_run_settled"
    DECISION_REQUESTED = "decision_requested"
    PROGRESS_REMINDER = "progress_reminder"
    UNAWAITED_RESULT = "unawaited_result"
    DELIVERY_SETTLED = "delivery_settled"
    INSTRUCTIONS_CHANGED = "instructions_changed"
    MAINTENANCE_DUE = "maintenance_due"
    CONTEXT_FULL = "context_full"


# Inputs that wake whenever nothing consumed them first.
_ALWAYS_WAKES = frozenset(
    {
        InboxInputKind.MESSAGE,
        InboxInputKind.DECISION_REQUESTED,
        InboxInputKind.PROGRESS_REMINDER,
        InboxInputKind.UNAWAITED_RESULT,
        InboxInputKind.DELIVERY_SETTLED,
        InboxInputKind.INSTRUCTIONS_CHANGED,
        InboxInputKind.MAINTENANCE_DUE,
        InboxInputKind.CONTEXT_FULL,
    }
)

_FAILED_OUTCOMES = frozenset({CodeRunOutcome.FAILED, CodeRunOutcome.INTERRUPTED})


def input_wakes(kind: InboxInputKind) -> bool:
    """Whether an unconsumed input of this kind wakes the model."""

    return kind in _ALWAYS_WAKES


def code_run_settlement_wakes(
    submission: CodeRunSubmission | None,
    *,
    claimed_inline: bool,
    outcome: CodeRunOutcome,
    operations: tuple[CodeRunOperationSummary, ...],
    progress_limited: bool,
) -> bool:
    """Whether one CodeRun settlement is an Inbox input for the model.

    A settlement the submitting inference received inline was consumed
    there, a judgment included. Otherwise a judgment wakes once. Maintenance
    code reports only to its own inference. Otherwise
    the submitter's `notify` decides, with its default chosen by origin: a
    model-submitted CodeRun reports every result, a subscription's reports
    only failures and unknown outcomes. A model chain that stopped making
    progress is not woken by its own settlements again.
    """

    if claimed_inline:
        return False
    if outcome is CodeRunOutcome.NEEDS_DECISION:
        return True
    if submission is None:
        return outcome in _FAILED_OUTCOMES
    if submission.origin is CodeRunOrigin.MAINTENANCE:
        return False
    if progress_limited:
        return submission.origin is CodeRunOrigin.SUBSCRIPTION
    notify = submission.effective_notify
    if notify is CodeRunNotify.ALWAYS:
        return True
    if notify is CodeRunNotify.NEVER:
        return False
    return outcome in _FAILED_OUTCOMES or any(
        operation.certainty is OperationOutcomeCertainty.MAY_HAVE_RUN
        for operation in operations
    )


__all__ = [
    "InboxInputKind",
    "code_run_settlement_wakes",
    "input_wakes",
]
