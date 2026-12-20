"""Open one file for the Host under a Context's file policy, without a process."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.verified_route import VerifiedRoute
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.filesystem_grant import grant_filesystem_route
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    HeldFilesystemTarget,
    HostFilesystemResources,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.filesystem_sources import FilesystemSourceRegistry
from returns.result import Success


@contextmanager
def authorized_host_file(
    path: str,
    *,
    purpose: str,
    replaced: str,
    policy: CurrentFilePolicy,
    projection: ContextFilesystemProjection,
    compiled: CompiledRunSandboxProfile,
    constructor_roots: tuple[Path, ...],
    revision: object,
    ownership: tuple[PermissionRequirement, ...] = (),
    approved_earlier: bool = True,
) -> Iterator[tuple[HeldFilesystemTarget, VerifiedRoute]]:
    """Hold one file the Context may read, proven to be the source it names.

    By default an earlier approval admitted the read, so only a denial refuses
    it. ``approved_earlier=False`` requires the permission to hold now.
    ``replaced`` is the refusal when the path leads to another source by now.
    """

    constructed_roots = {root.resolve() for root in constructor_roots}
    # Only physical constructor roots belong here. Process-home and
    # temporary overlay placements are not Host-origin source proof.
    declared_sources = FilesystemSourceRegistry(
        instance_id=policy.instance_id,
        bindings=(
            *projection.source_bindings(policy.instance_id, resolve=Path.resolve),
            *(
                binding
                for binding in compiled.sources.bindings
                if binding.native_root in constructed_roots
                and binding.identity.namespace is FilesystemNamespace.TASK
            ),
        ),
    )
    sources = FilesystemSourceRegistry(
        instance_id=policy.instance_id,
        bindings=tuple(
            binding
            for binding in declared_sources.bindings
            if binding.native_root.is_dir()
        ),
    )

    def veto(identity: FilesystemIdentity, extent: FilesystemObjectExtent) -> None:
        requirement = PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=identity.instance_id,
                namespace=identity.namespace,
                owner_context_id=identity.owner_context_id,
                path=identity.path,
                extent=extent,
            ),
            level=PermissionLevel.READ,
        )
        decision = policy.resolve((requirement,))
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )

    veto(declared_sources.object_at(Path(path)).identity, FilesystemObjectExtent.EXACT)
    with ExitStack() as stack:
        lease = NativeFilesystemLaunchLease.acquire(
            sources=sources,
            bindings=(),
            profile=SandboxProfile(profile_id=purpose),
            process_home_lease=None,
            constructor_private_tmp=False,
        )
        stack.callback(lease.close)
        resources = HostFilesystemResources(
            None,
            instance_id=policy.instance_id,
            origin_intents=lease.intents,
            storage_profile=compiled.profile,
        )
        stack.callback(resources.close)
        target = resources.prepare_host_target(path, proposal_veto=veto)
        stack.callback(target.close)
        granted = grant_filesystem_route(
            policy,
            target,
            required_access=FileAccess.READ_ONLY,
            extent=FilesystemObjectExtent.EXACT,
            ownership=ownership,
            revision=revision,
            approved_earlier=approved_earlier,
        )
        if not isinstance(granted, Success):
            refusal = granted.failure()
            raise PermissionError(refusal.sentence) from refusal.denial
        grant = granted.unwrap()
        stack.callback(grant.lease.end)
        route = grant.route
        if (
            target.identity
            != declared_sources.object_at(Path(target.canonical_path)).identity
            or route.requested_identity
            != declared_sources.object_at(Path(path)).identity
        ):
            raise PermissionError(replaced)
        yield target, route


__all__ = ["authorized_host_file"]
