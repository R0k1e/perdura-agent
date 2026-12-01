"""Reject unexpected Network effects in actor-only sandbox lifecycle fixtures."""

from perdura.abi.plugin.permission import PermissionRequirement


class NoTaskNetworkEffects:
    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> None:
        raise AssertionError("This lifecycle fixture cannot perform a Network effect")
