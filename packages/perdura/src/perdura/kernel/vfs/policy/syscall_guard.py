"""The refusal a syscall raises when its Step has no time left.

What it allows comes from `SyscallBudget`. `VFSDispatcher` applies that budget
to the provider call. This module owns the sentence the Agent reads.
"""

from __future__ import annotations

import math

from perdura.abi.execution.agent_failure import (
    CallOutcome,
    call_label,
    call_outcome_sentence,
)
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.execution.syscall_budget import SyscallBudget


class ProviderEntry:
    """Whether the provider was entered, read by the guard when it fires.

    Nothing the guard cancels before this is set has run, so the outcome is
    `TIMED_OUT`; once it is set the provider was cancelled mid-flight and the
    effect may have applied, which is `OUTCOME_UNKNOWN`. The dispatcher sets it
    immediately before it awaits the provider, which is the only moment that
    distinction is true.
    """

    __slots__ = ("_entered",)

    def __init__(self) -> None:
        self._entered = False

    def enter(self) -> None:
        self._entered = True

    @property
    def entered(self) -> bool:
        return self._entered


class KernelOperationTimeoutError(TimeoutError):
    """A syscall stopped at its ceiling, or refused before it started.

    Both are expected failures: the domain decided them, so each
    states its own plain sentence. Neither the sentence nor `str(exc)` carries
    an elapsed or a remaining number, so two uncaught repeats of one call share
    one failure signature; the numbers are in `details` for the operator.
    """

    def __init__(
        self,
        operation: str,
        *,
        tool: str | None,
        budget: SyscallBudget,
        entered: bool,
    ) -> None:
        self.operation = operation
        self.tool = tool or operation
        self.budget = budget
        self.entered = entered
        super().__init__(self.summary)

    @property
    def refused(self) -> bool:
        """Whether nothing ran because the call was refused before dispatch."""

        return not self.entered

    @property
    def outcome(self) -> OperationOutcome:
        if self.entered:
            return OperationOutcome.OUTCOME_UNKNOWN
        return OperationOutcome.TIMED_OUT

    @property
    def summary(self) -> str:
        if self.entered:
            return (
                f"{self.tool} was stopped after "
                f"{self.budget.stated_ceiling_seconds} s and may or may not have "
                "taken effect"
            )
        if self.budget.refused:
            return f"{self.tool} was not started: this code has too little time left"
        return (
            f"{self.tool} was not started within its limit of "
            f"{self.budget.stated_ceiling_seconds} s"
        )

    @property
    def agent_sentence(self) -> str:
        return self.sentence_for(call_label(self.tool) or self.tool)

    def sentence_for(self, call: str) -> str:
        """The sentence the Agent reads, naming `call` (a masked call label)."""

        if self.entered:
            return call_outcome_sentence(
                call,
                CallOutcome.OUTCOME_UNKNOWN,
                f"it was stopped after {self.budget.stated_ceiling_seconds} s. "
                "Longer work can run in the background: keep its Handle and "
                "await it in a later execution",
            )
        if self.budget.refused:
            return call_outcome_sentence(
                call,
                CallOutcome.NOT_STARTED,
                "this code has too little time left to run it and report back",
            )
        return call_outcome_sentence(
            call,
            CallOutcome.NOT_STARTED,
            f"it did not start within its limit of "
            f"{self.budget.stated_ceiling_seconds} s",
        )

    @property
    def details(self) -> dict[str, object]:
        # A call with no Step deadline has nothing left to count: an infinite
        # figure is stated as none, so the details stay a JSON document.
        return {
            "operation": self.operation,
            "ceiling": self.budget.ceiling.value,
            "limit_seconds": self.budget.limit_seconds,
            "allowed_seconds": _finite(self.budget.allowed_seconds),
            "available_seconds": _finite(self.budget.available_seconds),
            "remaining_seconds": _finite(self.budget.remaining_seconds),
        }


def _finite(seconds: float) -> float | None:
    return seconds if math.isfinite(seconds) else None


__all__ = [
    "KernelOperationTimeoutError",
    "ProviderEntry",
]
