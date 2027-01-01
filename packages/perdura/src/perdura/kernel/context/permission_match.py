"""Pure object, level, and lifetime matching for permission rules.

Neither the resolver nor the grant writer imports the other. Both use this
module, so a stored rule and an operator read agree without a cycle.
"""

from __future__ import annotations

from pathlib import PurePath

from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionObject,
    PermissionRuleLifetime,
)
from perdura.primitive.identities import ContextId


def object_covers(rule: PermissionObject, target: PermissionObject) -> bool:
    """Whether one canonical object names this exact target or contained path."""
    if rule.instance_id != target.instance_id:
        return False
    if isinstance(rule, AllPermissionObjects):
        return True
    if isinstance(rule, FilesystemPermissionObject) and isinstance(
        target, FilesystemPermissionObject
    ):
        return (
            rule.namespace is target.namespace
            and rule.owner_context_id == target.owner_context_id
            and (
                PurePath(target.path).is_relative_to(PurePath(rule.path))
                if rule.extent is FilesystemObjectExtent.DIRECTORY
                else rule.path == target.path
            )
        )
    return rule == target


def level_covers(granted: PermissionLevel, required: PermissionLevel) -> bool:
    if required is PermissionLevel.NONE:
        raise ValueError("An effect must require a positive permission level")
    if granted is PermissionLevel.NONE:
        return False
    return granted is PermissionLevel.READ_WRITE or required is PermissionLevel.READ


def rule_applies_to_context(
    rule: ObjectPermissionRule,
    declaring_context_id: ContextId,
    leaf_context_id: ContextId,
    goal_epoch: int,
) -> bool:
    """The same owner and lifetime boundary for enforcement and operator reads."""
    return rule.owner_context_id == declaring_context_id and (
        rule.lifetime is PermissionRuleLifetime.CONTINUING
        or (rule.owner_context_id == leaf_context_id and rule.goal_epoch == goal_epoch)
    )
