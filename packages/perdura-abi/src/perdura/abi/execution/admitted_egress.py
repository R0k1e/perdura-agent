"""The capability a call's admission grants for one network destination.

A web transfer is admitted at one boundary: the Host resolves the endpoint's
permission once and mints an ``AdmittedEgress`` for exactly that requirement,
under the permission revision it read. The transfer's transport asks the
capability instead of resolving again. A destination the capability does not
cover (a redirect to another endpoint) or a revision that moved is a new
boundary: the transport falls back to the full resolution, which is the only
way to a fresh grant.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.execution.verified_route import AdmissionLease
from perdura.abi.plugin.permission import PermissionRequirement

_MINT = object()


class AdmittedEgress:
    """One endpoint requirement, admitted under one permission revision.

    Opaque and immutable: only the grant entry point constructs it, through
    ``mint_admitted_egress``. ``admits`` is a constant-time comparison.
    """

    __slots__ = ("_lease", "requirement", "revision")

    _lease: AdmissionLease
    requirement: PermissionRequirement
    revision: object

    def __init__(
        self,
        mint: object,
        requirement: PermissionRequirement,
        revision: object,
        lease: AdmissionLease,
    ) -> None:
        if mint is not _MINT:
            raise TypeError("An AdmittedEgress is granted only by its admission")
        object.__setattr__(self, "requirement", requirement)
        object.__setattr__(self, "revision", revision)
        object.__setattr__(self, "_lease", lease)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("An AdmittedEgress is immutable")

    def admits(
        self, requirements: Iterable[PermissionRequirement], *, revision: object
    ) -> bool:
        """Whether this grant still covers exactly these requirements."""
        return (
            self._lease.open
            and self.revision == revision
            and all(item == self.requirement for item in requirements)
        )


def mint_admitted_egress(
    requirement: PermissionRequirement, revision: object, lease: AdmissionLease
) -> AdmittedEgress:
    """Called only by the grant entry point once it has resolved the requirement."""
    return AdmittedEgress(_MINT, requirement, revision, lease)
