"""The one entry point that grants a filesystem route: verify once, resolve once.

A call admission (a Step context, a transfer, a Host authority holding the
current policy) calls ``grant_filesystem_route`` and receives a
``FilesystemGrant`` or a closed ``Refusal``. Every inner layer takes the granted
``VerifiedRoute``; none of them walks the route or resolves permissions again.
"""

from perdura.abi.execution.context import FilesystemSourcePort
from perdura.abi.execution.verified_route import (
    AdmissionLease,
    ApprovalRequest,
    FilesystemGrant,
    Refusal,
    RefusalKind,
    ResolvedAuthority,
    RouteObservation,
    mint_verified_route,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from returns.result import Failure, Result, Success


def filesystem_requirement(
    target: FilesystemSourcePort, access: FileAccess, extent: FilesystemObjectExtent
) -> PermissionRequirement:
    identity = target.identity
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=identity.instance_id,
            namespace=identity.namespace,
            owner_context_id=identity.owner_context_id,
            path=identity.path,
            extent=extent,
        ),
        level=PermissionLevel.READ_WRITE
        if access is FileAccess.READ_WRITE
        else PermissionLevel.READ,
    )


def filesystem_refusal_aliases(
    observation: RouteObservation,
    *,
    extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
) -> tuple[FilesystemPermissionObject, ...]:
    requested = observation.requested_identity
    return tuple(
        FilesystemPermissionObject(
            instance_id=identity.instance_id,
            namespace=identity.namespace,
            owner_context_id=identity.owner_context_id,
            path=identity.path,
            extent=extent if identity == requested else FilesystemObjectExtent.EXACT,
        )
        for identity in dict.fromkeys((requested, *observation.alias_identities))
    )


def grant_filesystem_route(
    policy: CurrentFilePolicy,
    target: FilesystemSourcePort,
    *,
    required_access: FileAccess,
    extent: FilesystemObjectExtent,
    ownership: tuple[PermissionRequirement, ...],
    revision: object,
    approved_earlier: bool = False,
) -> Result[FilesystemGrant, Refusal]:
    """Verify the route once and resolve its requirement once.

    The caller holds the current policy for the whole synchronous effect.
    `approved_earlier` is for an effect whose approval was decided when it was
    admitted, which a later background read of the same source follows; a
    denial still refuses.
    """
    observation = target.observe_route()
    requirement = filesystem_requirement(target, required_access, extent)
    aliases = ((requirement, filesystem_refusal_aliases(observation, extent=extent)),)
    decision = policy.resolve(
        (requirement,), ownership=ownership, refusal_aliases=aliases
    )
    if decision.denied:
        error = PermissionDeniedError(
            decision.denied,
            writable_roots_only=decision.writable_roots_only,
            refusal=decision.refusal,
        )
        return Failure(
            Refusal(RefusalKind.DENIED, detail=decision.refusal, denial=error)
        )
    if decision.missing and not approved_earlier:
        return Failure(
            Refusal(
                RefusalKind.NEEDS_APPROVAL,
                approval=ApprovalRequest(
                    (requirement,), ownership, aliases, observation
                ),
            )
        )
    lease = AdmissionLease()
    route = mint_verified_route(target, observation, requirement, revision, lease)
    return Success(
        FilesystemGrant(route, ResolvedAuthority((requirement,), revision), lease)
    )
