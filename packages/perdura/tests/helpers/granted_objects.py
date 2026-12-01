"""A granted-object capability for a test double of the grant entry point."""

from perdura.abi.execution.verified_route import (
    AdmissionLease,
    GrantedObject,
    mint_granted_object,
)
from perdura.abi.plugin.permission import PermissionRequirement


def granted(requirements: tuple[PermissionRequirement, ...]) -> GrantedObject:
    return mint_granted_object(tuple(requirements), object(), AdmissionLease())
