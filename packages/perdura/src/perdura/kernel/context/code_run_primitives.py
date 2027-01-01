"""Pure CodeRun constants, stop points, and decision signal shared with the sandbox.

Kept free of kernel row, communication, and execution-model imports so the
resident sandbox process loads only these wire primitives.
"""

from __future__ import annotations

from collections.abc import Sequence

from perdura.primitive.identities import MessageId
from perdura.primitive.text import OBSERVATION_TEXT_CHAR_LIMIT
from pydantic import BaseModel, ConfigDict, Field

# How long synchronous code may hold its Agent's event loop before the model is
# told which CodeRun holds it and where.
CODE_LOOP_BLOCKED_SECONDS = 5.0
OUTPUT_TAIL_CHARS = OBSERVATION_TEXT_CHAR_LIMIT
TRACEBACK_CHARS = 8000


class CodeDecisionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=2000)
    evidence: tuple[MessageId, ...] = Field(default=(), max_length=32)


class NeedsDecision(Exception):
    """Ask for a new inference after this code invocation settles."""

    def __init__(self, reason: str, *, evidence: Sequence[MessageId] = ()) -> None:
        self.request = CodeDecisionRequest(reason=reason, evidence=tuple(evidence))
        super().__init__(self.request.reason)


class CodeRunStopPoint(BaseModel):
    """Where a CodeRun was when its process stopped running it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    line: int | None = Field(default=None, ge=1)
    text: str | None = None
    waiting_for: str | None = None


__all__ = [
    "CODE_LOOP_BLOCKED_SECONDS",
    "OUTPUT_TAIL_CHARS",
    "TRACEBACK_CHARS",
    "CodeDecisionRequest",
    "CodeRunStopPoint",
    "NeedsDecision",
]
