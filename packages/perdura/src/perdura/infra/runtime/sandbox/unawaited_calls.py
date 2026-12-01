"""The async visible calls a Step's block made and never awaited.

An un-awaited call performs nothing. A block that ends without an error while
one is pending fails its Step, so the Agent learns the call did not happen.
The ``summary`` is the repeat signature and carries no callee or line; the
cause reaches the Agent in the sentence.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.tool.unawaited_call import UnawaitedCallGuard
from pydantic import BaseModel, ConfigDict, Field

UNAWAITED_CALL_SUMMARY = (
    "Async visible call not awaited: the block ended while a call it made was "
    "never awaited."
)


class UnawaitedCall(BaseModel):
    """One pending call: the callee as the guard spells it and its line."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    callee: str = Field(min_length=1)
    line: int | None


class StepUnawaitedCalls:
    """One Step's pending ledger of un-awaited async visible calls."""

    def __init__(self, line_source: Callable[[], int | None]) -> None:
        self._line_source = line_source
        self._pending: dict[UnawaitedCallGuard, UnawaitedCall] = {}

    def register(self, guard: UnawaitedCallGuard, *, callee: str) -> None:
        self._pending[guard] = UnawaitedCall(callee=callee, line=self._line_source())

    def settle(self, guard: UnawaitedCallGuard) -> None:
        self._pending.pop(guard, None)

    def pending(self) -> tuple[UnawaitedCall, ...]:
        return tuple(self._pending.values())


def _named(call: UnawaitedCall) -> str:
    where = "" if call.line is None else f" at line {call.line}"
    return f"{call.callee}(...){where}"


def unawaited_calls_sentence(calls: tuple[UnawaitedCall, ...]) -> str:
    """The sentence the Agent reads: each call, its line, and the fix."""

    if not calls:
        raise ValueError("unawaited_calls_sentence requires at least one call")
    named = "; ".join(_named(call) for call in calls)
    example = calls[0].callee
    subject = "it" if len(calls) == 1 else "they"
    return (
        f"Not awaited, so {subject} did nothing: {named}. "
        f"An async call runs only when awaited: write 'await {example}(...)'."
    )


__all__ = [
    "UNAWAITED_CALL_SUMMARY",
    "StepUnawaitedCalls",
    "UnawaitedCall",
    "unawaited_calls_sentence",
]
