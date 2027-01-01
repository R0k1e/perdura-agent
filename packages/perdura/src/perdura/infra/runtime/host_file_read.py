"""Open one file for the Host under a Context's file policy, without a process."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from perdura.abi.execution.context import (
    FilesystemCreationPort,
    FilesystemTargetPort,
)
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.verified_route import VerifiedRoute
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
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
from perdura.primitive.identities import ContextId, InstanceId, RunId
from returns.result import Success


def _declared_sources(
    policy: CurrentFilePolicy,
    projection: ContextFilesystemProjection,
    compiled: CompiledRunSandboxProfile,
    constructor_roots: tuple[Path, ...],
) -> FilesystemSourceRegistry:
    constructed_roots = {root.resolve() for root in constructor_roots}
    # Only physical constructor roots belong here. Process-home and
    # temporary overlay placements are not Host-origin source proof.
    return FilesystemSourceRegistry(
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


@contextmanager
def _host_resources(
    declared: FilesystemSourceRegistry, storage: SandboxProfile, *, purpose: str
) -> Iterator[HostFilesystemResources]:
    with ExitStack() as failed:
        lease = NativeFilesystemLaunchLease.acquire(
            sources=FilesystemSourceRegistry(
                instance_id=declared.instance_id,
                bindings=tuple(
                    binding
                    for binding in declared.bindings
                    if binding.native_root.is_dir()
                ),
            ),
            bindings=(),
            profile=SandboxProfile(profile_id=purpose),
            process_home_lease=None,
            constructor_private_tmp=False,
        )
        failed.callback(lease.close)
        resources = HostFilesystemResources(
            None,
            instance_id=declared.instance_id,
            origin_intents=lease.intents,
            storage_profile=storage,
            release_sources=lease.close,
        )
        failed.pop_all()
    try:
        yield resources
    finally:
        resources.close()


@dataclass
class HostCallFiles:
    """The files of one call whose code ended: the Host opens them when asked.

    A command that the call started keeps the files it was given until it ends.
    """

    policy: CurrentFilePolicy
    projection: ContextFilesystemProjection
    compiled: CompiledRunSandboxProfile
    constructor_roots: tuple[Path, ...]
    _held: ExitStack = field(default_factory=ExitStack)
    _opened: HostFilesystemResources | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_failure: object) -> None:
        self._held.close()

    def lookup(
        self, instance_id: InstanceId, context_id: ContextId, run_id: RunId | None
    ) -> Self:
        if (instance_id, context_id, run_id) != (
            self.policy.instance_id,
            self.policy.context_id,
            None,
        ):
            raise PermissionError("Host files belong to another call")
        return self

    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]:
        return self.compiled.ownership

    @property
    def host_resources(self) -> HostFilesystemResources:
        if self._opened is None:
            self._opened = self._held.enter_context(
                _host_resources(
                    _declared_sources(
                        self.policy,
                        self.projection,
                        self.compiled,
                        self.constructor_roots,
                    ),
                    self.compiled.profile,
                    purpose="call-without-process",
                )
            )
        return self._opened

    def prepare_target(
        self,
        path: str,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        *,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort:
        return self.host_resources.prepare_host_target(
            path, extent, follow_final_symlink=follow_final_symlink
        )

    def prepare_creation(self, path: str) -> FilesystemCreationPort:
        return self.host_resources.prepare_creation(path)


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

    declared_sources = _declared_sources(
        policy, projection, compiled, constructor_roots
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
    with (
        _host_resources(
            declared_sources, compiled.profile, purpose=purpose
        ) as resources,
        ExitStack() as stack,
    ):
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


__all__ = ["HostCallFiles", "authorized_host_file"]
