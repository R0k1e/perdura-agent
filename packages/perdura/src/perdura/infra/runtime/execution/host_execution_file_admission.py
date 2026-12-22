"""Shared current-policy admission for native and Host-owned execution sources."""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Protocol

from anyio.to_thread import run_sync
from perdura.abi.execution.context import (
    FilesystemCreationPort,
    FilesystemSourcePort,
    FilesystemTargetPort,
)
from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.task_environment import PreparedTaskEnvironmentPort
from perdura.abi.execution.verified_route import (
    AdmissionLease,
    FilesystemAdmission,
    FilesystemGrant,
    Refusal,
    VerifiedRoute,
    mint_verified_route,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.infra.runtime.execution.prepared_task_environment import (
    prepare_task_environment,
)
from perdura.infra.runtime.filesystem_grant import (
    filesystem_refusal_aliases,
    filesystem_requirement,
    grant_filesystem_route,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.primitive.identities import ContextId, InstanceId
from returns.result import Result, Success


class CurrentFilePolicyResolver(Protocol):
    def __call__(self) -> AbstractAsyncContextManager[CurrentFilePolicy]: ...


def filesystem_refusal_error(refusal: Refusal) -> PermissionError:
    if refusal.denial is not None:
        return refusal.denial
    return PermissionError(refusal.sentence)


class HostExecutionFileAdmission(ABC):
    """Admit held sources using the current policy of an explicit owner."""

    context_id: ContextId
    file_policy_resolver: CurrentFilePolicyResolver
    execution_profile_resolver: Callable[[CurrentFilePolicy], ExecutionFilesystemPlan]
    publication_profile_resolver: Callable[[CurrentFilePolicy], SandboxProfile] | None

    @property
    @abstractmethod
    def instance_id(self) -> InstanceId: ...

    @property
    @abstractmethod
    def filesystem_ownership(self) -> tuple[PermissionRequirement, ...]: ...

    @abstractmethod
    def file_service_resources(self) -> HostFilesystemResources: ...

    @abstractmethod
    def permission_revision(self) -> object: ...

    @abstractmethod
    async def require_execution_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        missing: tuple[PermissionRequirement, ...],
        ownership: tuple[PermissionRequirement, ...],
        refusal_aliases: FilesystemRefusalAliases,
    ) -> None: ...

    def filesystem_proposal_veto(
        self,
        policy: CurrentFilePolicy,
        required_access: FileAccess,
    ) -> Callable[[FilesystemIdentity, FilesystemObjectExtent], None]:
        """Consume only current NONE for a constructor's naming proposal."""
        if (policy.context_id, policy.instance_id) != (
            self.context_id,
            self.instance_id,
        ):
            raise PermissionError("File policy belongs to another owner")

        def veto(proposal: FilesystemIdentity, extent: FilesystemObjectExtent) -> None:
            requirement = PermissionRequirement(
                object=FilesystemPermissionObject(
                    instance_id=proposal.instance_id,
                    namespace=proposal.namespace,
                    owner_context_id=proposal.owner_context_id,
                    path=proposal.path,
                    extent=extent,
                ),
                level=PermissionLevel.READ_WRITE
                if required_access is FileAccess.READ_WRITE
                else PermissionLevel.READ,
            )
            # The owner's own roots count here as they do for its grant.
            decision = policy.resolve(
                (requirement,), ownership=self.filesystem_ownership
            )
            if decision.denied:
                raise PermissionDeniedError(
                    decision.denied,
                    writable_roots_only=decision.writable_roots_only,
                    refusal=decision.refusal,
                )
            # A naming proposal proves neither a source nor permission. Missing
            # and positive results are discarded; held evidence is resolved later.

        return veto

    async def publication_storage(self) -> SandboxProfile:
        """The storage boundary that decides what this owner may publish."""
        resolve = self.publication_profile_resolver
        if resolve is None:
            raise PermissionError("Publication requires its storage boundary")
        async with self.file_policy_resolver() as policy:
            return resolve(policy)

    async def prepare_file_service_target(
        self,
        path: str,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort:
        resources = self.file_service_resources()
        async with self.file_policy_resolver() as policy:
            proposal_veto = self.filesystem_proposal_veto(policy, required_access)

            def acquire() -> FilesystemTargetPort:
                resolve_profile = self.publication_profile_resolver
                return resources.prepare_target(
                    path,
                    extent=extent,
                    follow_final_symlink=follow_final_symlink,
                    is_write=required_access is FileAccess.READ_WRITE,
                    proposal_veto=proposal_veto,
                    storage_profile=None
                    if resolve_profile is None
                    else resolve_profile(policy),
                )

            return await run_sync(acquire)

    async def prepare_file_service_creation(
        self,
        path: str,
        *,
        required_access: FileAccess = FileAccess.READ_WRITE,
    ) -> FilesystemCreationPort:
        resources = self.file_service_resources()
        async with self.file_policy_resolver() as policy:
            proposal_veto = self.filesystem_proposal_veto(policy, required_access)
            return resources.prepare_creation(
                path,
                is_write=required_access is FileAccess.READ_WRITE,
                proposal_veto=proposal_veto,
                storage_profile=None
                if self.publication_profile_resolver is None
                else self.publication_profile_resolver(policy),
            )

    def grant_filesystem_held(
        self,
        policy: CurrentFilePolicy,
        target: FilesystemSourcePort,
        required_access: FileAccess,
        extent: FilesystemObjectExtent,
    ) -> Result[FilesystemGrant, Refusal]:
        if (policy.context_id, policy.instance_id) != (
            self.context_id,
            self.instance_id,
        ):
            raise PermissionError("File policy belongs to another owner")
        return grant_filesystem_route(
            policy,
            target,
            required_access=required_access,
            extent=extent,
            ownership=self.filesystem_ownership,
            revision=self.permission_revision(),
        )

    async def grant_filesystem(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> Result[FilesystemGrant, Refusal]:
        async with self.file_policy_resolver() as policy:
            return self.grant_filesystem_held(policy, target, required_access, extent)

    async def admit_filesystem(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> FilesystemAdmission:
        result = await self.grant_filesystem(
            target, required_access=required_access, extent=extent
        )
        if isinstance(result, Success):
            grant = result.unwrap()
            grant.lease.end()
            route = grant.route
            return FilesystemAdmission(
                route.requirement,
                filesystem_refusal_aliases(route.observation, extent=extent),
                route.observation,
            )
        refusal = result.failure()
        request = refusal.approval
        if request is not None:
            return FilesystemAdmission(
                request.requirements[0],
                request.refusal_aliases[0][1],
                request.observation,
            )
        raise filesystem_refusal_error(refusal)

    async def prepare_task_environment(
        self, *, workdir: Path, shared_dir: Path | None
    ) -> PreparedTaskEnvironmentPort:
        return await prepare_task_environment(
            self, workdir=workdir, shared_dir=shared_dir
        )

    @asynccontextmanager
    async def authorized_execution(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
        verify: tuple[FilesystemSourcePort, ...] = (),
    ) -> AsyncIterator[ExecutionFilesystemPlan]:
        async with self.authorized_execution_routes(
            requirements,
            ownership=ownership,
            refusal_aliases=refusal_aliases,
            verify=verify,
        ) as (plan, _routes):
            yield plan

    @asynccontextmanager
    async def authorized_execution_routes(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
        verify: tuple[FilesystemSourcePort, ...] = (),
        read: tuple[FilesystemSourcePort, ...] = (),
    ) -> AsyncIterator[tuple[ExecutionFilesystemPlan, tuple[VerifiedRoute, ...]]]:
        """Authorize one execution once, verifying each named source in the same hold.

        `verify` sources are only checked current; `read` sources are also
        granted a verified route for a read, whose requirements the caller has
        already named in `requirements`.
        """
        while True:
            async with self.file_policy_resolver() as policy:
                if (policy.context_id, policy.instance_id) != (
                    self.context_id,
                    self.instance_id,
                ):
                    raise PermissionError("Execution policy belongs to another owner")
                decision = policy.resolve(
                    requirements, ownership=ownership, refusal_aliases=refusal_aliases
                )
                if decision.denied:
                    raise PermissionDeniedError(
                        decision.denied,
                        writable_roots_only=decision.writable_roots_only,
                        refusal=decision.refusal,
                    )
                if not decision.missing:
                    for source in verify:
                        source.observe_route()
                    lease = AdmissionLease()
                    revision = self.permission_revision()
                    routes = tuple(
                        mint_verified_route(
                            source,
                            source.observe_route(),
                            filesystem_requirement(
                                source,
                                FileAccess.READ_ONLY,
                                FilesystemObjectExtent.EXACT,
                            ),
                            revision,
                            lease,
                        )
                        for source in read
                    )
                    try:
                        plan = await run_sync(self.execution_profile_resolver, policy)
                        yield plan, routes
                    finally:
                        lease.end()
                    return
            await self.require_execution_permissions(
                requirements,
                missing=decision.missing,
                ownership=ownership,
                refusal_aliases=refusal_aliases,
            )
