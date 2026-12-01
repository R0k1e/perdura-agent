"""Hold the actual current Run sources while selecting an Email CA file."""

from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.email import (
    AdmittedEmailCertificate,
    EmailExecutionOwner,
    PreparedEmailCertificate,
)
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextSnapshotPort,
)
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_environment_root,
    context_media_inputs_root,
    context_runtime_root,
)
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.execution.sandbox_launch import RunSandboxProfileResolver
from perdura.infra.runtime.filesystem_grant import grant_filesystem_route
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.context.filesystem_sources import FilesystemSourceRegistry
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.run.runtime_projection import run_rebind_authority
from returns.result import Success


@dataclass(frozen=True)
class EmailCertificateAuthority:
    contexts: ContextSnapshotPort
    configurations: ContextRuntimeQueries
    coordinator: ContextAdmissionCoordinator
    filesystems: CurrentRunFilesystem
    directories: ContextDirectories
    profile: RunSandboxProfileResolver

    @asynccontextmanager
    async def prepare(
        self, execution: EmailExecutionOwner, path: str
    ) -> AsyncIterator[AdmittedEmailCertificate]:
        async with self.coordinator.hold():
            state = await self.contexts.snapshot(execution.context_id)
            run = state.run(execution.run_id)
            projection = await self.filesystems.projection_held(run)
            policy = await self.configurations.runtime_file_policy(state)
            authority = run_rebind_authority(state, run, file_policy=policy)
            root = self.directories.instance_root
            compiled = self.profile(
                activation=RunActivation(**authority.model_dump()),
                projection=projection,
                runtime_root=context_runtime_root(root, execution.context_id),
                environment_root=context_environment_root(root, execution.context_id),
                media_inputs_root=context_media_inputs_root(root, execution.context_id),
                constructor_private_tmp=False,
            )
            constructed_roots = {
                item.resolve()
                for item in (
                    context_runtime_root(root, execution.context_id),
                    context_environment_root(root, execution.context_id),
                    context_media_inputs_root(root, execution.context_id),
                )
            }
            # Only physical constructor roots belong here. Process-home and
            # temporary overlay placements are not Host-origin source proof.
            declared_sources = FilesystemSourceRegistry(
                instance_id=policy.instance_id,
                bindings=(
                    *projection.source_bindings(
                        policy.instance_id, resolve=Path.resolve
                    ),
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

            def veto(
                identity: FilesystemIdentity, extent: FilesystemObjectExtent
            ) -> None:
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

            veto(
                declared_sources.object_at(Path(path)).identity,
                FilesystemObjectExtent.EXACT,
            )
            with ExitStack() as stack:
                lease = NativeFilesystemLaunchLease.acquire(
                    sources=sources,
                    bindings=(),
                    profile=SandboxProfile(profile_id="email-ca-sources"),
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
                    ownership=(),
                    revision=self.configurations.permission_revision(
                        execution.context_id
                    ),
                    approved_earlier=True,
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
                    raise PermissionError(
                        "Email CA constructor source is no longer available"
                    )
                yield AdmittedEmailCertificate(
                    PreparedEmailCertificate(path, target, route.observation), route
                )
