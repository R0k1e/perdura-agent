"""Workspace grants: the sandbox leavings a person allowed one Context.

A grant answered on a card is either once, for one Operation, or for the
workspace. A workspace grant is durable state of the Context that asked: one
`context.workspace_granted` fact records it, the Context's snapshot holds it,
and it survives Host restarts. It ends when the person revokes it, when the
authorization epoch advances, or when the Context closes. A child Agent starts
with its parent's workspace grants as they stand at its creation; a grant made
or revoked later stays on the Context it targeted.
"""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.current_state_records import ContextWorkspaceGrants
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field

GRANT_WORKSPACE = CommandName("context.grant_workspace")
REVOKE_WORKSPACE_GRANT = CommandName("context.revoke_workspace_grant")
CONTEXT_WORKSPACE_GRANTED = parse_message_name("context.workspace_granted")
CONTEXT_WORKSPACE_GRANT_REVOKED = parse_message_name("context.workspace_grant_revoked")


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


class ContextWorkspaceGrantRevoked(BaseModel):
    """A person took back one sandbox leaving previously allowed for this task."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    entry: AlwaysAllowEntry
    removed: bool = True


class RevokeWorkspaceGrant(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    entry: AlwaysAllowEntry
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def add_workspace_grants(
    held: ContextWorkspaceGrants | None,
    entries: tuple[AlwaysAllowEntry, ...],
    *,
    at: OccurredAt,
) -> ContextWorkspaceGrants | None:
    """Return the updated row with ``entries`` added at ``at``, or None if unchanged."""

    existing = () if held is None else held.items()
    seen = {entry for entry, _ in existing}
    added = tuple((entry, at) for entry in dict.fromkeys(entries) if entry not in seen)
    if not added:
        return None
    combined = (*existing, *added)
    return ContextWorkspaceGrants(
        entries=tuple(entry for entry, _ in combined),
        granted_at=tuple(timestamp for _, timestamp in combined),
    )


def remove_workspace_grant(
    held: ContextWorkspaceGrants | None,
    entry: AlwaysAllowEntry,
) -> tuple[bool, ContextWorkspaceGrants | None]:
    """Remove one exact entry, preserving the remaining entries and timestamps."""

    if held is None or entry not in held.entries:
        return False, held
    remaining = tuple(
        (item, timestamp) for item, timestamp in held.items() if item != entry
    )
    if not remaining:
        return True, None
    timestamps = tuple(timestamp for _, timestamp in remaining)
    return True, ContextWorkspaceGrants(
        entries=tuple(item for item, _ in remaining),
        granted_at=timestamps
        if any(timestamp is not None for timestamp in timestamps)
        else (),
    )
