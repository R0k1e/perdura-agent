"""Workspace grants: the sandbox leavings a person allowed one Context.

A grant answered on a card is either once, for one Operation, or for the
workspace. A workspace grant is durable state of the Context that asked: one
`context.workspace_granted` fact records it, the Context's snapshot holds it,
and it survives Host restarts. It ends when the authorization epoch advances
or the Context closes. A child Agent starts with its parent's workspace grants
as they stand at its creation; a grant made later stays on the Context that
received it.
"""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field

GRANT_WORKSPACE = CommandName("context.grant_workspace")
CONTEXT_WORKSPACE_GRANTED = parse_message_name("context.workspace_granted")


class ContextWorkspaceGranted(BaseModel):
    """A person allowed these leavings for this Context's workspace.

    ``goal_epoch`` is the authorization epoch the answered card belongs to; a
    grant of an older epoch is refused.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    goal_epoch: int = Field(ge=0)
    entries: tuple[AlwaysAllowEntry, ...] = Field(min_length=1)
    # The approval card the person answered.
    request_message_id: MessageId


class GrantWorkspace(ContextWorkspaceGranted):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
