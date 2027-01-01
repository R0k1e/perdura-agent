"""One admission hold for the last requirement check and the effect claim."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    PermissionDisclosureContext,
    PermissionRequirement,
    RequestDisplay,
)

EffectClaim = Callable[[], Awaitable[None]]


class PreparedEffectAdmission:
    """Recheck a prepared effect and claim its entry before the provider runs.

    The default claims immediately. A context that owns the admission
    coordinator rechecks the exact requirements and crosses the claim while
    that coordinator is held, then releases it before provider work.
    """

    async def admit_prepared_effect(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
        needs_its_code: bool = False,
        claim: EffectClaim,
    ) -> GrantedObject | None:
        del requirements, reason, ownership, disclosure, refusal_aliases, display
        del needs_its_code
        await claim()
        return None
