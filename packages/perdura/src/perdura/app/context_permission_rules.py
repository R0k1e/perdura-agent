"""Materialize operator drafts into canonical Context-owned permission rules."""

from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionRulesDraft,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import CommandId, ContextId


def materialize_permission_rules(
    draft: PermissionRulesDraft,
    *,
    context_id: ContextId,
    goal_epoch: int,
    command_id: CommandId,
    existing: tuple[ObjectPermissionRule, ...] = (),
) -> PermissionConfiguration:
    """Preserve unchanged local facts and stamp actual new operator decisions."""
    by_id = {rule.id: rule for rule in existing}
    rules: list[ObjectPermissionRule] = []
    selected_ids: set[str] = set()
    for ordinal, item in enumerate(draft.rules):
        recorded = None if item.id is None else by_id.get(item.id)
        if item.id is not None and (
            recorded is None
            or recorded.owner_context_id != context_id
            or item.id in selected_ids
        ):
            raise ValueError("Permission edit must name distinct locally owned rules")
        if item.id is not None:
            selected_ids.add(item.id)
        if recorded is not None and (
            recorded.object,
            recorded.level,
            recorded.lifetime,
        ) == (item.object, item.level, item.lifetime):
            rules.append(recorded)
        else:
            rules.append(
                ObjectPermissionRule(
                    id=item.id
                    if item.id is not None
                    else derive_intent_digest(
                        "context-permission-rule", str(command_id), str(ordinal)
                    ),
                    object=item.object,
                    level=item.level,
                    lifetime=item.lifetime,
                    owner_context_id=context_id,
                    goal_epoch=goal_epoch
                    if item.lifetime is PermissionRuleLifetime.TASK
                    else None,
                    provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                    approval_message_id=None,
                )
            )
    return PermissionConfiguration(rules=tuple(rules))
