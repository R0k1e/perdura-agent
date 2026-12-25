"""Tell an Agent that a workspace or child Agent it created delivered a result.

An Agent delivers a result by completing a WorkItem with files, and it may keep
working after that. This notice names the result to the Agent that created it,
in the execution that did so.
"""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    WakeAlways,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field

CONTEXT_RESULT_DELIVERED = parse_message_name("context.result_delivered")
RECORD_CONTEXT_RESULT_DELIVERED = CommandName("context.record_result_delivered")


class DeliveredResultFile(BaseModel):
    """One delivered file: its resource id and its name."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class ContextResultDelivered(BaseModel):
    """A result the Agent `context_id` delivered, told to its creator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    operation_id: OperationId
    owner_run_id: RunId
    title: str | None
    files: tuple[DeliveredResultFile, ...] = Field(min_length=1)


class RecordContextResultDelivered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    delivered: ContextResultDelivered
    message_id: MessageId
    occurred_at: OccurredAt


# The creator's own input: a released child tells it once its store opens.
# Only ReleasedResultDelivery submits this command, and only for an Inference
# the upgrade marked `owes_results`, so a native child never sends it. v0.1.4
# declared the same notice with WakeAlways; a notice it already told stays
# read, because the upgrade builds the Inbox from the stored frames.
RESULT_DELIVERED_VISIBILITY = MessageVisibility(
    inbox=True,
    wake=WakeAlways(),
)


__all__ = [
    "CONTEXT_RESULT_DELIVERED",
    "RECORD_CONTEXT_RESULT_DELIVERED",
    "RESULT_DELIVERED_VISIBILITY",
    "ContextResultDelivered",
    "DeliveredResultFile",
    "RecordContextResultDelivered",
]
