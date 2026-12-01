"""The one entry point that grants a network destination: resolve once, mint once.

A call admission that has just resolved an endpoint requirement under the
current policy calls ``grant_egress`` and receives an ``AdmittedEgress`` or a
closed ``Refusal``. The transfer's transport carries the capability and does not
resolve the same endpoint again while the permission revision it was granted
under holds.
"""

from perdura.abi.execution.admitted_egress import AdmittedEgress, mint_admitted_egress
from perdura.abi.execution.verified_route import (
    AdmissionLease,
    Refusal,
    RefusalKind,
)
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    PermissionRequirement,
)
from returns.result import Failure, Result, Success


def grant_egress(
    requirement: PermissionRequirement,
    *,
    revision: object,
    lease: AdmissionLease,
) -> Result[AdmittedEgress, Refusal]:
    """Grant an endpoint requirement the caller has just resolved as admitted."""
    if not isinstance(requirement.object, NetworkEndpointPermissionObject):
        return Failure(
            Refusal(
                RefusalKind.OUT_OF_SCOPE,
                detail="Only a network endpoint can be admitted as egress.",
            )
        )
    return Success(mint_admitted_egress(requirement, revision, lease))
