"""Capture startup dotenv bytes from the constructor's actual Host sources."""

import sys
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.context import FilesystemCreationPort, FilesystemTargetPort
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.execution.verified_route import VerifiedRoute
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.infra.runtime.filesystem_grant import grant_filesystem_route
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.filesystem_sources import FilesystemSourceRegistry
from returns.result import Success


def _file_object(identity: FilesystemIdentity) -> FilesystemPermissionObject:
    return FilesystemPermissionObject(
        instance_id=identity.instance_id,
        namespace=identity.namespace,
        owner_context_id=identity.owner_context_id,
        path=identity.path,
    )


def _read_requirement(identity: FilesystemIdentity) -> PermissionRequirement:
    return PermissionRequirement(
        object=_file_object(identity), level=PermissionLevel.READ
    )


@dataclass(frozen=True)
class _StartupDotenvSource:
    entry: FilesystemTargetPort | FilesystemCreationPort
    target: FilesystemTargetPort | None

    def capture(self, route: VerifiedRoute) -> str | None:
        if self.target is None:
            return None
        return self.target.read_bytes(route, limit=sys.maxsize).decode("utf-8")


def capture_startup_task_dotenv(
    *,
    policy: CurrentFilePolicy,
    filesystem: ContextFilesystemProjection,
    storage_profile: SandboxProfile,
) -> CapturedTaskDotenv:
    """Read exact optional files under one held current-lineage policy.

    The caller holds the current lineage admission while this synchronous
    capture runs. The source lease proves constructor directories through Host
    descriptors; it neither publishes nor attests a Task filesystem view.
    """
    if policy.context_id != filesystem.context_id:
        raise PermissionError("Startup filesystem belongs to another Context")
    sources = FilesystemSourceRegistry(
        instance_id=policy.instance_id,
        bindings=filesystem.source_bindings(policy.instance_id, resolve=Path.resolve),
    )
    paths = (filesystem.shared_root / ".env", filesystem.workdir / ".env")

    def proposal_veto(
        identity: FilesystemIdentity, extent: FilesystemObjectExtent
    ) -> None:
        if extent is not FilesystemObjectExtent.EXACT:
            raise PermissionError("Startup dotenv requires an exact file")
        decision = policy.resolve((_read_requirement(identity),))
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )

    # Refuse known prohibitions before acquiring even optional-file metadata.
    for path in paths:
        proposal_veto(sources.object_at(path).identity, FilesystemObjectExtent.EXACT)

    with ExitStack() as stack:
        lease = NativeFilesystemLaunchLease.acquire(
            sources=sources,
            bindings=(),
            profile=SandboxProfile(profile_id="startup-dotenv-sources"),
            process_home_lease=None,
            constructor_private_tmp=False,
        )
        stack.callback(lease.close)
        resources = HostFilesystemResources(
            None,
            instance_id=policy.instance_id,
            origin_intents=lease.intents,
            storage_profile=storage_profile,
        )
        stack.callback(resources.close)
        entries: list[_StartupDotenvSource] = []
        for path in paths:
            try:
                target = resources.prepare_host_target(
                    str(path),
                    FilesystemObjectExtent.EXACT,
                    is_write=False,
                    proposal_veto=proposal_veto,
                )
                entry: FilesystemTargetPort | FilesystemCreationPort = target
            except FileNotFoundError:
                entry = resources.prepare_host_creation(
                    str(path),
                    is_write=False,
                    proposal_veto=proposal_veto,
                )
                target = None
            stack.callback(entry.close)
            entries.append(_StartupDotenvSource(entry, target))
        ownership = filesystem.ownership(policy.instance_id, resolve=Path.resolve)
        contents: list[str | None] = []
        for source in entries:
            granted = grant_filesystem_route(
                policy,
                source.entry,
                required_access=FileAccess.READ_ONLY,
                extent=FilesystemObjectExtent.EXACT,
                ownership=ownership,
                revision=object(),
            )
            if not isinstance(granted, Success):
                refusal = granted.failure()
                if refusal.denial is not None:
                    raise refusal.denial
                raise PermissionUnavailableError(
                    refusal.approval.requirements if refusal.approval else (),
                    reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                )
            grant = granted.unwrap()
            try:
                contents.append(source.capture(grant.route))
            finally:
                grant.lease.end()
        return CapturedTaskDotenv(job_text=contents[0], task_text=contents[1])
