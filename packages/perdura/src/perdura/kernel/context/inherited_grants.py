"""The workspace grants a child Agent starts with, read from its parent's rows."""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.plugin.interaction_protocol import ApprovalDecision
from perdura.abi.plugin.permission import ObjectPermissionRule, PermissionRuleLifetime
from perdura.kernel.communication.card_queries import approval_answer
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.rows import PERMISSION_RULE, WORKSPACE_GRANTS, context_of
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId


def grants_for_child(
    rows: RowReader, child_context_id: ContextId
) -> tuple[tuple[AlwaysAllowEntry, ...], tuple[ObjectPermissionRule, ...]]:
    """The sandbox leavings as they are, and each current workspace rule as its own.

    A rule of the parent's current goal becomes the child's rule of its first
    goal. Continuing rules are not copied: they reach the child through its
    lineage. Nor is a rule that Allow once left, which older records still
    hold: that answer was for one call.
    """

    context = context_of(rows)
    held = rows.get(WORKSPACE_GRANTS, "singleton")
    return () if held is None else held.entries, tuple(
        rule.model_copy(
            update={
                "id": derive_intent_digest(
                    "inherited-workspace-grant", rule.id, str(child_context_id)
                ),
                "owner_context_id": child_context_id,
                "goal_epoch": INITIAL_PERMISSION_GOAL_EPOCH,
            }
        )
        for rule in rows.all(PERMISSION_RULE)
        if rule.lifetime is PermissionRuleLifetime.TASK
        and rule.owner_context_id == context.context_id
        and rule.goal_epoch == context.permission_goal_epoch
        and not _was_allowed_once(rows, rule)
    )


def _was_allowed_once(rows: RowReader, rule: ObjectPermissionRule) -> bool:
    card = rule.approval_message_id
    answer = None if card is None else approval_answer(rows, card)
    return answer is not None and answer.decision is ApprovalDecision.APPROVE


__all__ = ["grants_for_child"]
