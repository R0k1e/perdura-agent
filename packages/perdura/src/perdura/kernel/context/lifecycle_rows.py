"""Close a Context, and open it again.

A Context closes in two steps: the request stops new work, and the close is
recorded once everything it runs has ended. A person who asks to close what an
automatic reclaim already closed archives it, so no message opens it again.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.permission import PermissionRuleLifetime
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.current_state_records import ContextReclaimArchive
from perdura.kernel.context.lifecycle_commands import (
    CONTEXT_CLOSE_REQUESTED,
    CONTEXT_CLOSED,
    CONTEXT_RECLAIM_ARCHIVED,
    CONTEXT_REOPENED,
    FINALIZE_CONTEXT_CLOSE,
    REOPEN_CONTEXT,
    REQUEST_CONTEXT_CLOSE,
    ContextClosed,
    ContextCloseRequested,
    ContextReclaimArchived,
    ContextReopened,
    FinalizeContextClose,
    LifecycleCommand,
    ReopenContext,
    RequestContextClose,
    close_open_revision,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.open_lineage import require_open_ancestors
from perdura.kernel.context.rows import (
    PERMISSION_RULE,
    RECLAIM_ARCHIVE,
    WORKSPACE_GRANTS,
    ContextTransaction,
    active_inference,
    context_record,
)
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName


def request_close(tx: ContextTransaction, data: RequestContextClose) -> None:
    """Stop new work, or archive a Context that is closing or closed already."""

    context = _own_context(tx, data)
    if context.lifecycle is not ContextLifecycle.OPEN and data.is_operator_request:
        _archive_reclaim(tx, context, data)
        return
    _require_current(context, data)
    if context.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused(
            "Context is not open; retry the original close Command"
        )
    tx.delete(tx.get(RECLAIM_ARCHIVE, "singleton"))
    _move(tx, context, ContextLifecycle.CLOSING)
    tx.fact(
        data.message_id,
        CONTEXT_CLOSE_REQUESTED,
        ContextCloseRequested(
            context_id=data.context_id, expected_revision=data.expected_revision
        ),
        at=data.occurred_at,
        source=data.source,
    )


def _archive_reclaim(
    tx: ContextTransaction, context: ContextMetadata, data: RequestContextClose
) -> None:
    open_revision = close_open_revision(context)
    if (
        open_revision is None
        or not open_revision <= data.expected_revision <= context.revision
        or tx.get(RECLAIM_ARCHIVE, "singleton") is not None
    ):
        raise ContextCommandRefused("Archive does not match the current reclaim")
    # The revision stays: it identifies the closes of this cascade below it.
    tx.put(ContextReclaimArchive())
    tx.fact(
        data.message_id,
        CONTEXT_RECLAIM_ARCHIVED,
        ContextReclaimArchived(
            context_id=data.context_id, expected_revision=data.expected_revision
        ),
        at=data.occurred_at,
        source=data.source,
    )


def finalize_close(tx: ContextTransaction, data: FinalizeContextClose) -> None:
    """Record the close, which ends the grants and rules made for its work."""

    context = _own_context(tx, data)
    if has_open_code(tx):
        raise ContextCommandRefused(
            "Context closure requires every submitted CodeRun to settle"
        )
    _require_current(context, data)
    _require_settled(tx)
    if context.lifecycle is not ContextLifecycle.CLOSING:
        raise ContextCommandRefused("Only a closing Context can finalize closure")
    tx.delete(
        tx.get(WORKSPACE_GRANTS, "singleton"),
        *(
            rule
            for rule in tx.all(PERMISSION_RULE)
            if rule.lifetime is not PermissionRuleLifetime.CONTINUING
        ),
    )
    _move(
        tx,
        context.model_copy(
            update={"permission_goal_epoch": context.permission_goal_epoch + 1}
        ),
        ContextLifecycle.CLOSED,
    )
    tx.fact(
        data.message_id,
        CONTEXT_CLOSED,
        ContextClosed(
            context_id=data.context_id, expected_revision=data.expected_revision
        ),
        at=data.occurred_at,
        source=data.source,
    )


def reopen(tx: ContextTransaction, data: ReopenContext) -> None:
    """Open a closed Context whose every ancestor is open. Nothing below follows."""

    context = _own_context(tx, data)
    if data.lineage.nodes[-1] != context_record(tx):
        raise ContextCommandRefused("Reopen lineage is stale for its owning Context")
    require_open_ancestors(data.lineage.nodes[:-1])
    _require_current(context, data)
    _require_settled(tx)
    if context.lifecycle is not ContextLifecycle.CLOSED:
        raise ContextCommandRefused("Only a closed Context can be reopened")
    tx.delete(tx.get(RECLAIM_ARCHIVE, "singleton"))
    _move(tx, context, ContextLifecycle.OPEN)
    tx.fact(
        data.message_id,
        CONTEXT_REOPENED,
        ContextReopened(
            context_id=data.context_id, expected_revision=data.expected_revision
        ),
        at=data.occurred_at,
        source=data.source,
    )


def _own_context(tx: ContextTransaction, data: LifecycleCommand) -> ContextMetadata:
    context = tx.context
    if data.context_id != context.context_id:
        raise ContextCommandRefused("Lifecycle transition targets another Context")
    return context


def _require_current(context: ContextMetadata, data: LifecycleCommand) -> None:
    if data.expected_revision != context.revision:
        raise ContextCommandRefused("Context lifecycle revision is stale")
    if context.opened_message_id is None:
        raise ContextCommandRefused("Context has not opened its store")


def _require_settled(tx: ContextTransaction) -> None:
    if active_inference(tx) is not None:
        raise ContextCommandRefused(
            "Context lifecycle transition requires every owned execution to settle"
        )


def _move(
    tx: ContextTransaction, context: ContextMetadata, lifecycle: ContextLifecycle
) -> None:
    tx.put(
        context.model_copy(
            update={"lifecycle": lifecycle, "revision": context.revision + 1}
        )
    )


def _reopen_content(data: ReopenContext) -> object:
    """The lineage is read again on a retry: it is checked, not asked for."""

    return ContextReopened(
        context_id=data.context_id, expected_revision=data.expected_revision
    ).model_dump(mode="json")


LIFECYCLE_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    REQUEST_CONTEXT_CLOSE: row_command(RequestContextClose, request_close),
    FINALIZE_CONTEXT_CLOSE: row_command(FinalizeContextClose, finalize_close),
    REOPEN_CONTEXT: row_command(ReopenContext, reopen, _reopen_content),
}


__all__ = ["LIFECYCLE_COMMANDS"]
