"""Recursive durable Context identity and lifecycle boundary values."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated

from perdura.primitive.identities import ContextId, WorkItemId
from pydantic import AfterValidator, BaseModel, ConfigDict, Field


@unique
class ContextLifecycle(StrEnum):
    OPEN = "open"
    CLOSING = "closing"
    CLOSED = "closed"


@unique
class ContextAvailability(StrEnum):
    """Whether a Context's owner serves now; an unavailable one states why."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


@unique
class ContextControlAction(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"
    # Try again: a new execution for a Context whose latest execution failed.
    RETRY = "retry"


@unique
class ContextExecutionStatus(StrEnum):
    IDLE = "idle"
    WORKING = "working"
    WAITING = "waiting"
    PAUSED = "paused"
    FAILED = "failed"


@unique
class ContextTitleSource(StrEnum):
    UNKNOWN = "unknown"
    AUTO = "auto"
    MANUAL = "manual"


class ContextRevision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    revision: int = Field(ge=0)


class ResultRef(BaseModel):
    """One immutable result version of a WorkItem."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    work_item_id: WorkItemId
    version: int = Field(ge=1)


@unique
class ReferenceMode(StrEnum):
    PINNED = "pinned"
    LIVE = "live"


def validate_context_instructions(value: str) -> str:
    """Preserve empty and authored instructions; refuse nonempty whitespace."""
    if value and not value.strip():
        raise ValueError(
            "Context instructions must be empty or contain non-whitespace text"
        )
    return value


ContextInstructions = Annotated[str, AfterValidator(validate_context_instructions)]
