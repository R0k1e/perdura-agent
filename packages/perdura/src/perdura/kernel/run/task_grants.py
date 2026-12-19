"""Task-lifetime views and expiry over the Context object-rule collection."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.permission import PermissionRuleLifetime
from perdura.kernel.run.final_failure import run_finally_failed
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import RunRecord

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


def ends_refusals(run: RunRecord) -> bool:
    """Whether this Run's end also ends the refusals its work received.

    A Run that returned or finally failed ends them: the next request starts
    new work and may ask again. A cancelled Run and an idle maintenance round
    end nothing.
    """

    return not is_idle_maintenance(run.invocation) and (
        run.phase is RunPhase.SUCCEEDED or run_finally_failed(run)
    )


def end_task_rules(state: ContextState) -> ContextState:
    """End the Context's workspace grants and its non-continuing rules.

    Workspace authority lasts as long as the Context: it survives a Host
    restart, a finished or failed Run and revised instructions, and only the
    Context's close ends it.
    """

    record = state.record
    permissions = record.declarations.permissions.model_copy(
        update={
            "rules": tuple(
                rule
                for rule in record.declarations.permissions.rules
                if rule.lifetime is PermissionRuleLifetime.CONTINUING
            )
        }
    )
    # Security edits require an open Context, so only an open one needs the
    # revision that makes an edit read before expiry stale. While closing, the
    # closing revision identifies the archive cascade a restore reopens, and
    # finalize and reopen each advance the revision anyway.
    revision = (
        record.revision + 1
        if record.lifecycle is ContextLifecycle.OPEN
        else record.revision
    )
    return state.model_copy(
        update={
            # Workspace grants end with the epoch they were answered in.
            "workspace_grants": (),
            "record": record.model_copy(
                update={
                    "permission_goal_epoch": record.permission_goal_epoch + 1,
                    "revision": revision,
                    "declarations": record.declarations.model_copy(
                        update={"permissions": permissions}
                    ),
                }
            ),
        }
    )
