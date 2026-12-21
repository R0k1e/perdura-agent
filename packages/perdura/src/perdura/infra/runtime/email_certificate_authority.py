"""Hold the actual current Run sources while selecting an Email CA file."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from perdura.abi.plugin.email import (
    AdmittedEmailCertificate,
    EmailExecutionOwner,
    PreparedEmailCertificate,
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
from perdura.infra.runtime.host_file_read import authorized_host_file
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.run.runtime_projection import run_rebind_authority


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
            run = await self.configurations.run_with_configuration(
                state.run(execution.run_id)
            )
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
            with authorized_host_file(
                path,
                purpose="email-ca-sources",
                replaced="Email CA constructor source is no longer available",
                policy=policy,
                projection=projection,
                compiled=compiled,
                constructor_roots=(
                    context_runtime_root(root, execution.context_id),
                    context_environment_root(root, execution.context_id),
                    context_media_inputs_root(root, execution.context_id),
                ),
                revision=self.configurations.permission_revision(execution.context_id),
            ) as (target, route):
                yield AdmittedEmailCertificate(
                    PreparedEmailCertificate(path, target, route.observation), route
                )
