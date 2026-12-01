"""Canonical resource identities for authenticated Agent IM setup."""

import json

from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)
from perdura.primitive.identities import ContextId, InstanceId


def im_setup_permission(
    instance_id: InstanceId,
    context_id: ContextId,
    *,
    platform: str,
    name: str,
    session_id: str | None = None,
) -> PermissionRequirement:
    """A profile reservation or one already-owned setup session."""
    return PermissionRequirement(
        object=RuntimeResourcePermissionObject(
            instance_id=instance_id,
            context_id=context_id,
            resource_kind=(
                "gateway_setup_profile"
                if session_id is None
                else "gateway_setup_session"
            ),
            resource_identity=(
                json.dumps((platform, name), separators=(",", ":"))
                if session_id is None
                else session_id
            ),
        ),
        level=PermissionLevel.READ_WRITE,
    )
