"""The network and filesystem authority of a registered Web transfer."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from perdura.abi.execution.context import FilesystemEntryPort
from perdura.abi.execution.verified_route import (
    AdmissionLease,
    GrantedObject,
    RouteObservation,
    VerifiedRoute,
    mint_verified_route,
)
from perdura.abi.execution.web_transfer_admission import (
    WebTransferAdmission,
    WebTransferGrant,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    NetworkEndpointPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.object_grant import grant_objects, unwrap_grant
from perdura.kernel.context.permissions import (
    level_covers,
    object_covers,
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import ContextLineage


def web_transfer_requirements(
    admission: WebTransferAdmission,
) -> tuple[PermissionRequirement, ...]:
    return (
        admission.directory,
        admission.endpoint,
        *(
            PermissionRequirement(
                object=secret_binding_object(
                    admission.directory.object.instance_id, binding
                ),
                level=PermissionLevel.READ,
            )
            for binding in admission.bindings
        ),
    )


@dataclass(frozen=True)
class WebTransferOperation:
    coordinator: ContextAdmissionCoordinator
    grant: WebTransferGrant
    read_authority_held: Callable[
        [], Awaitable[tuple[ContextLineage, tuple[PermissionRequirement, ...]]]
    ]
    permission_revision: Callable[[], object]
    write_revision: Callable[[], object]

    def _require_current(
        self,
        lineage: ContextLineage,
        ownership: tuple[PermissionRequirement, ...],
        requirements: tuple[PermissionRequirement, ...],
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> None:
        admission = self.grant.admission
        egress = self.grant.egress
        covered = web_transfer_requirements(admission)
        if egress.admits((admission.endpoint,), revision=self.permission_revision()):
            # Granted once at admission and the permission revision has not
            # moved, so its endpoint is not resolved again with each effect.
            covered = tuple(item for item in covered if item != admission.endpoint)
        original_endpoint = admission.endpoint.object
        if not isinstance(original_endpoint, NetworkEndpointPermissionObject):
            raise ValueError("Web transfer admission has no canonical endpoint")

        def within_effect(requirement: PermissionRequirement) -> bool:
            target = requirement.object
            if isinstance(target, NetworkEndpointPermissionObject):
                # HTTP redirects retain the acquired Task route and operation
                # variant; current policy decides each concrete destination.
                # A credentialed request follows a cross-origin redirect: the
                # transfer's redirect guard strips every credential header from
                # the first cross-origin hop onward, including a later return
                # to the original origin, so only same-origin hops keep them.
                return (
                    target.instance_id == original_endpoint.instance_id
                    and target.namespace is original_endpoint.namespace
                    and requirement.level is admission.endpoint.level
                )
            return any(
                object_covers(granted.object, target)
                and level_covers(granted.level, requirement.level)
                for granted in covered
            )

        if any(not within_effect(requirement) for requirement in requirements):
            raise PermissionUnavailableError(
                requirements, reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
            )
        # Admission bounds the original effect; it never replaces the current
        # positive rules or their task lifetime.
        complete = tuple(dict.fromkeys((*covered, *requirements)))
        aliases: dict[
            PermissionRequirement, tuple[FilesystemPermissionObject, ...]
        ] = {}
        for requirement, targets in (*admission.refusal_aliases, *refusal_aliases):
            aliases[requirement] = tuple(
                dict.fromkeys((*aliases.get(requirement, ()), *targets))
            )
        decision = resolve_context_permissions(
            lineage,
            complete,
            goal_epoch=lineage.nodes[-1].permission_goal_epoch,
            ownership=ownership,
            refusal_aliases=tuple(aliases.items()),
        )
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )
        if decision.missing:
            raise PermissionUnavailableError(
                decision.missing, reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
            )

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str = "Continue the admitted Web transfer effect",
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> GrantedObject:
        if any(requirement not in requirements for requirement in ownership):
            raise ContextAccessDenied(
                "Download ownership hints must name the requested effects"
            )
        async with self.coordinator.hold():
            lineage, owned = await self.read_authority_held()
            revision = self.permission_revision()

            async def resolve() -> None:
                if not self.grant.egress.admits(requirements, revision=revision):
                    self._require_current(lineage, owned, requirements, refusal_aliases)

            return unwrap_grant(
                await grant_objects(resolve, requirements, revision=revision)
            )

    @asynccontextmanager
    async def admit_filesystem_routes(
        self,
        targets: tuple[FilesystemEntryPort, ...],
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AsyncIterator[tuple[VerifiedRoute, ...]]:
        if not targets:
            raise ValueError("A Web filesystem effect requires an actual target")
        async with self.coordinator.hold():
            lineage, owned = await self.read_authority_held()
            requirements: list[PermissionRequirement] = []
            refusal_aliases: list[
                tuple[PermissionRequirement, tuple[FilesystemPermissionObject, ...]]
            ] = []
            observations: list[RouteObservation] = []
            for target in targets:
                observation = target.observe_route()
                observations.append(observation)
                requirement = PermissionRequirement(
                    object=FilesystemPermissionObject(
                        **target.identity.model_dump(), extent=extent
                    ),
                    level=PermissionLevel.READ_WRITE
                    if required_access is FileAccess.READ_WRITE
                    else PermissionLevel.READ,
                )
                aliases = tuple(
                    FilesystemPermissionObject(**alias.model_dump())
                    for alias in observation.alias_identities
                )
                requirements.append(requirement)
                refusal_aliases.append((requirement, aliases))
            self._require_current(
                lineage, owned, tuple(requirements), tuple(refusal_aliases)
            )
            revision = self.permission_revision()
            lease = AdmissionLease()
            routes = tuple(
                mint_verified_route(target, observation, requirement, revision, lease)
                for target, observation, requirement in zip(
                    targets, observations, requirements, strict=True
                )
            )
            # One hold covers every entry of the precise synchronous mutation.
            # The caller never waits for network bytes inside this boundary.
            try:
                yield routes
            finally:
                lease.end()

    @asynccontextmanager
    async def admit_filesystem_route(
        self,
        target: FilesystemEntryPort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AsyncIterator[VerifiedRoute]:
        async with self.admit_filesystem_routes(
            (target,), required_access=required_access, extent=extent
        ) as routes:
            yield routes[0]
