"""Canonical versioned lifecycle transitions for one durable Context owner."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    MessageSource,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict, Field

REQUEST_CONTEXT_CLOSE = CommandName("context.request_close")
FINALIZE_CONTEXT_CLOSE = CommandName("context.finalize_close")
REOPEN_CONTEXT = CommandName("context.reopen")
CONTEXT_CLOSE_REQUESTED = parse_message_name("context.close_requested")
CONTEXT_RECLAIM_ARCHIVED = parse_message_name("context.reclaim_archived")
CONTEXT_CLOSED = parse_message_name("context.closed")
CONTEXT_REOPENED = parse_message_name("context.reopened")
OPERATOR_LIFECYCLE_COMPONENT = RuntimeComponentId("context.lifecycle.operator")


class _LifecycleChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)


class ContextCloseRequested(_LifecycleChange):
    pass


class ContextReclaimArchived(_LifecycleChange):
    pass


class ContextClosed(_LifecycleChange):
    pass


class ContextReopened(_LifecycleChange):
    pass


class RequestContextClose(ContextCloseRequested):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource

    @property
    def is_operator_request(self) -> bool:
        return (
            isinstance(self.source, RuntimeMessageSource)
            and self.source.component_id == OPERATOR_LIFECYCLE_COMPONENT
        )


class FinalizeContextClose(ContextClosed):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ReopenContext(ContextReopened):
    """Reopen one closed Context whose every ancestor is open.

    `lineage` is the target's ancestry read under the admission hold; the
    decision validates it as Run admission does. Reopen never cascades.
    """

    lineage: ContextLineage
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


type LifecycleCommand = RequestContextClose | FinalizeContextClose | ReopenContext


def close_open_revision(record: ContextMetadata) -> int | None:
    """Open revision that began the current close cascade."""
    if record.lifecycle is ContextLifecycle.CLOSING and record.revision >= 1:
        return record.revision - 1
    if record.lifecycle is ContextLifecycle.CLOSED and record.revision >= 2:
        return record.revision - 2
    return None
