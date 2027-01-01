"""What an Agent delegated, and how each delegation ended."""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.work.records import WorkDelegation, WorkPhase
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field

# The text a delegation names its task with, bounded like a WorkItem goal.
DELEGATION_TASK_MAX_CHARS = 4000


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


class Delegation(WorkDelegation):
    """One task an Agent, or an operator, asked another Agent to do.

    Its row in the delegator's store is the one record of the request: what is
    handed over is read from it, also when a Host stopped before the receiver
    had it. The receiver keeps the part `WorkDelegation` declares on its
    WorkItem. Only ``outcome`` changes, once for each end of that item.
    """

    receiver_context_id: ContextId
    work_item_id: WorkItemId
    task: str = Field(min_length=1, max_length=DELEGATION_TASK_MAX_CHARS)
    done_when: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    attachments: tuple[ResourceAttachment, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    sent_at: OccurredAt
    # The CodeRun that delegated it, and what its narrower work lets a child do.
    code_run_id: CodeRunId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    outcome: DelegationOutcome | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def asked(self) -> WorkDelegation:
        """What the receiver's WorkItem keeps of it."""

        return WorkDelegation(
            **{name: getattr(self, name) for name in WorkDelegation.model_fields}
        )


__all__ = ["DELEGATION_TASK_MAX_CHARS", "Delegation", "DelegationOutcome"]
