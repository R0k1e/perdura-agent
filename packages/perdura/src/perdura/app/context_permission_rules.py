"""Materialize operator drafts into canonical Context-owned permission rules."""

from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ContextPermissionObject,
    ExecutionEnvironmentPermissionObject,
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionObject,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionRulesDraft,
    PluginBindingPermissionObject,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import CommandId, ContextId

# What the sandbox mode, the approval policy and always-allow decide.
_SANDBOX_OBJECTS = {
    FilesystemPermissionObject: ("a file", "the path"),
    NetworkEndpointPermissionObject: ("a network address", "the address"),
    PluginBindingPermissionObject: ("a change to a Plugin", "the Plugin"),
    ExecutionEnvironmentPermissionObject: ("a command", "the command"),
}


def rule_can_name(target: PermissionObject) -> bool:
    """Whether any rule of this object decides something."""

    return type(target) not in _SANDBOX_OBJECTS


def rule_without_effect(draft: PermissionRulesDraft) -> str | None:
    """Why a rule of this edit would decide nothing, and what does instead."""

    for item in draft.rules:
        sandboxed = _SANDBOX_OBJECTS.get(type(item.object))
        if sandboxed is not None:
            named, entry = sandboxed
            return (
                f"A rule cannot block or allow {named}. "
                f"Set the sandbox mode, or remove {entry} from always-allow."
            )
        if (
            isinstance(item.object, ContextPermissionObject)
            and item.level is PermissionLevel.NONE
        ):
            return (
                "A rule cannot forbid a workspace: its own Agent works there. "
                "Pause or close the workspace instead. Such a rule stored by an "
                "earlier version has no effect; leave it out."
            )
        if (
            isinstance(item.object, AllPermissionObjects)
            and item.level is not PermissionLevel.NONE
        ):
            return (
                "A rule cannot allow everything. "
                "Allow each account or conversation itself, or set the sandbox mode."
            )
    return None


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
