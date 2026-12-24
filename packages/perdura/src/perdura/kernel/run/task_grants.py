"""Task-lifetime views and expiry over the Context object-rule collection."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.permission import PermissionRuleLifetime
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.rows import CODE_RUN_RECORD, INFERENCE, context_of
from perdura.kernel.messaging.rows import RowReader

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


def refusal_stands(rows: RowReader, card: PostedCommunicationMessage) -> bool:
    """Whether a refused card still answers for the work that asked.

    A refusal of a CodeRun's card lasts until that code settled and an
    Inference that could read its result has ended: the one that submitted it,
    or one admitted after it settled. Any other refusal is of a released Run
    and lasted until that Run ended.
    """

    record = (
        None
        if card.code_run_id is None
        else rows.get(CODE_RUN_RECORD, str(card.code_run_id))
    )
    if record is None:
        ended_at = context_of(rows).refusals_ended_at
        return ended_at is None or card.occurred_at > ended_at
    settled_at = record.settled_at
    if settled_at is None:
        return True
    return not any(
        _inference_ends_refusals(admission)
        and admission.lifecycle is not None
        and admission.lifecycle.settled_at is not None
        and admission.lifecycle.settled_at >= settled_at
        and (
            admission.origin.operation_id == record.inference_id
            or admission.admitted_at >= settled_at
        )
        for admission in rows.where(INFERENCE, "ended_turn", "1")
    )


def _inference_ends_refusals(admission: InferenceAdmission) -> bool:
    """Whether this Inference's end also ends the refusals its work received.

    An Inference that succeeded or failed ends them; a cancelled one and a maintenance round end nothing.
    """

    lifecycle = admission.lifecycle
    return lifecycle is not None and lifecycle.phase in (
        InferencePhase.SUCCEEDED,
        InferencePhase.FAILED,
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
