"""Resource authority indexes for tests that do not study owner scope.

Which owner on a Context's binding chain contributes a host driver is the subject
of ``tests/unit/extension/tools/test_shell_session_filesystem_boundary.py``. Other
test fixes the authority and varies what it reports, so it builds an index that
answers by Handle type alone.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.plugin.ownership import ContributionOwnerChain
from perdura.kernel.execution.handle_authorities import (
    HeldObjectAuthority,
    RunResourceAuthority,
)
from perdura.kernel.execution.handle_recovery import (
    ResourceAuthorityIndex,
)


class HandleTypeResourceAuthorities:
    """Answer with a fixed authority per Handle type, whatever chain asks."""

    def __init__(
        self,
        authorities: Mapping[str, HeldObjectAuthority],
        *,
        task_resources: tuple[RunResourceAuthority, ...] = (),
    ) -> None:
        self._authorities = dict(authorities)
        self._task_resources = task_resources

    def run_resource_authorities(
        self,
        *,
        chain: ContributionOwnerChain,
    ) -> tuple[RunResourceAuthority, ...]:
        del chain
        return self._task_resources

    def resolve_held_object_authority(
        self,
        handle_type: str,
        *,
        chain: ContributionOwnerChain,
    ) -> HeldObjectAuthority | None:
        del chain
        return self._authorities.get(handle_type)


NO_RESOURCE_AUTHORITIES: ResourceAuthorityIndex = HandleTypeResourceAuthorities({})

__all__ = [
    "NO_RESOURCE_AUTHORITIES",
    "HandleTypeResourceAuthorities",
]
