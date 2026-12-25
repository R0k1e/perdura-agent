"""The delegator's ledger of what it delegated and how each delegation ended."""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.work.records import WorkParentRef, WorkPhase
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field


class DelegationOutcome(BaseModel):
    """How a delegated WorkItem ended, as the delegator received it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    terminal_message_id: MessageId
    phase: WorkPhase
    cancellation: WorkCancellationOutcome | None = None
    # The delivered files, in the delegator's own resources.
    attachments: tuple[ResourceAttachment, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


class DelegationRecord(BaseModel):
    """One row of the delegator's ledger of what it delegated."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    delegation_id: MessageId
    receiver_context_id: ContextId
    work_item_id: WorkItemId
    request_message_id: MessageId
    task: str
    anchor_message_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    parent: WorkParentRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sent_at: OccurredAt
    # The CodeRun that delegated it.
    code_run_id: CodeRunId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    outcome: DelegationOutcome | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


__all__ = ["DelegationOutcome", "DelegationRecord"]
