"""Canonical Run parking reasons."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict, Field


class PendingHandleReference(BaseModel):
    """A Handle a historical Step report named as not ready; never written now."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handle_type: str = Field(min_length=1)
    operation_id: OperationId = Field(min_length=1)


@unique
class RunWaitReasonKind(StrEnum):
    """The closed reason recorded when a Run parks."""

    REQUESTED = "requested"
    REQUESTED_SIGNAL_SWALLOWED = "requested_signal_swallowed"
    # The Step ended because a call of its own was waiting for an approval and
    # the Step's compute budget could not cover the wait.
    APPROVAL_PENDING = "approval_pending"


class RunWaitReason(BaseModel):
    """Why a Run is parked in ``RunPhase.WAITING``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: RunWaitReasonKind
    # Historical Step-report field. get() never parks; new Steps leave this None.
    not_ready_handle: PendingHandleReference | None = None
    # The seconds after which the park's deadline wakes the Task; None for a
    # park that waits for a wake alone.
    timeout_seconds: float | None = Field(default=None, gt=0)


__all__ = ["PendingHandleReference", "RunWaitReason", "RunWaitReasonKind"]
