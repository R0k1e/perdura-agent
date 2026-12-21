"""Read the current version of a Context's sources with the Context's authority."""

import sys
from dataclasses import dataclass
from importlib import import_module
from mimetypes import guess_type
from pathlib import Path
from types import ModuleType

from perdura.abi.execution.network import NetworkEgressPort
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.sandbox_policy import NO_REQUEST_FLAGS, RequestFlags
from perdura.abi.execution.source_version import SourceRead, SourceVersion
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.network_permission import NetworkPermissionAdmission
from perdura.abi.plugin.resource import MediaType
from perdura.bootstrap.context_python_execution import ContextPythonRuntimeFactory
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_root,
)
from perdura.infra.runtime.context_live_permissions import RunLivePermissionFactory
from perdura.infra.runtime.context_submission_files import (
    PreparedPublicationFile,
    submitted_location,
)
from perdura.infra.runtime.execution.context_network_admission import (
    CallNetworkAdmission,
    ContextNetworkAdmission,
)
from perdura.infra.runtime.execution.process_environment_preparation import (
    capture_startup_task_dotenv,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.host_file_read import (
    HostCallFiles,
    authorized_host_file,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    require_published_storage,
)
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.infra.runtime.source_reconciliation import (
    PAGE_CHECK_SECONDS,
    ReadPage,
    SourceUnavailable,
    changed_sources,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.source_basis import entry_reads, maintained_entries
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.inference_prompt import ChangedSource
from perdura.kernel.run.runtime_projection import (
    with_run_security,
)
from perdura.primitive.identities import ContextId, OperationId


def context_network_admission(
    runtime: ContextPythonRuntimeFactory, context_id: ContextId
) -> ContextNetworkAdmission:
    """What the Context's permissions admit now, without asking anyone."""

    return ContextNetworkAdmission(
        context_id=context_id,
        approval_grants=runtime.approval_grants,
        contexts=runtime.contexts,
        live_permissions=RunLivePermissionFactory(
            runtime.contexts,
            runtime.configurations,
            runtime.coordinator,
            runtime.authorities.filesystems,
        ).for_context(context_id),
        resource_is_open=lambda: True,
    )


def call_network(
    runtime: ContextPythonRuntimeFactory,
    context_id: ContextId,
    network: TaskEgressAuthority,
    call: NetworkPermissionAdmission,
    operation_id: OperationId,
) -> NetworkEgressPort:
    """The route of one call of code: its traffic asks through the call's card."""

    return network.with_admission(
        CallNetworkAdmission(
            call, operation_id, context_network_admission(runtime, context_id)
        )
    )


def context_task_network(
    runtime: ContextPythonRuntimeFactory,
    *,
    policy: CurrentFilePolicy,
    filesystem: ContextFilesystemProjection,
    boundary: ResolvedProcessBoundary,
    dotenv: CapturedTaskDotenv,
) -> TaskEgressAuthority:
    """The network route this Context's own code uses.

    It admits under the Context's current permissions and never asks a person;
    a call of code asks through its own card (`call_network`).
    """

    return TaskEgressAuthority(
        admission=context_network_admission(runtime, policy.context_id),
        instance_id=policy.instance_id,
        task_environment=build_task_process_environment(
            host_environment=runtime.host_environment,
            host_execution=runtime.security.host_execution,
            task_dotenv=dotenv,
            workdir=filesystem.workdir,
            runtime={},
            isolation_released=boundary.isolation_released,
        ),
        isolation_released=boundary.isolation_released,
        upstream_proxy=runtime.upstream_proxy,
    )


def page_reader(network: TaskEgressAuthority) -> ReadPage:
    """Ask a page for its version under the Context's permissions.

    It never asks a person: a page the Context may not read now cannot be
    checked.
    """

    async def read(source: SourceRead) -> SourceVersion | None:
        # The Web plugin owns HTTP, and is first needed by a page that was read.
        pages: ModuleType = import_module("perdura.plugins.builtin.web.source_version")
        try:
            return await pages.current_page_version(
                source, network, timeout_seconds=PAGE_CHECK_SECONDS
            )
        except pages.PageVersionUnavailable as error:
            raise SourceUnavailable(str(error)) from error
        except PermissionError as error:
            raise SourceUnavailable("this Agent may not read the page now") from error

    return read


@dataclass(frozen=True)
class HostFileAuthority:
    """What this Context's code may reach, as its calls are checked."""

    policy: CurrentFilePolicy
    configuration: ResolvedContext
    filesystem: ContextFilesystemProjection
    boundary: ResolvedProcessBoundary
    compiled: CompiledRunSandboxProfile
    constructor_roots: tuple[Path, ...]


async def host_file_authority_held(
    runtime: ContextPythonRuntimeFactory,
    state: ContextState,
    *,
    security: RequestFlags = NO_REQUEST_FLAGS,
) -> HostFileAuthority:
    """Read the Context's current file authority without its process.

    ``security`` holds the flags of the request whose code it is read for.
    The caller holds the admission coordinator.
    """

    root = runtime.instance_root
    context_id = state.record.context_id
    runtime_root = context_runtime_root(root, context_id)
    environment_root = context_environment_root(root, context_id)
    media_inputs_root = context_media_inputs_root(root, context_id)
    policy = with_run_security(
        await runtime.configurations.runtime_file_policy(state), security
    )
    configuration = await runtime.configurations.configuration_for_held(state)
    filesystem = runtime.authorities.filesystems.context_projection_held(configuration)
    boundary = resolve_boundary_for_mode(
        runtime.process_boundary, policy.lineage.sandbox
    )
    return HostFileAuthority(
        policy=policy,
        configuration=configuration,
        filesystem=filesystem,
        boundary=boundary,
        compiled=runtime.profile.compile_for_owner(
            policy=policy,
            configuration=configuration,
            projection=filesystem,
            runtime_root=runtime_root,
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
            constructor_private_tmp=False,
            runtime_ipc_root=None,
            isolation_released=boundary.isolation_released,
            publication_only=False,
            constructs_process_home=False,
        ),
        constructor_roots=(runtime_root, environment_root, media_inputs_root),
    )


@dataclass(frozen=True)
class HostContextFiles:
    """One Context's files and network, as the Host reaches them without its process."""

    policy: CurrentFilePolicy
    projection: ContextFilesystemProjection
    compiled: CompiledRunSandboxProfile
    constructor_roots: tuple[Path, ...]
    network: TaskEgressAuthority
    user_timezone: str | None

    def call_files(self) -> HostCallFiles:
        return HostCallFiles(
            self.policy, self.projection, self.compiled, self.constructor_roots
        )

    def read_source(self, path: str) -> bytes:
        """A file the Context read before, for a comparison of its version."""

        with authorized_host_file(
            path,
            purpose="source-version",
            replaced="The file is no longer the source it was named by",
            policy=self.policy,
            projection=self.projection,
            compiled=self.compiled,
            constructor_roots=self.constructor_roots,
            revision=self.policy,
        ) as (target, route):
            return target.read_bytes(route, limit=sys.maxsize)

    def read(self, path: str, policy: CurrentFilePolicy) -> PreparedPublicationFile:
        """Freeze the bytes of one file the Context may publish under ``policy``."""

        if policy.context_id != self.projection.context_id:
            raise PermissionError("Publication file policy belongs to another Context")
        profile = self.compiled.profile
        requested = str(self.projection.workdir / Path(path))
        require_published_storage(profile, path, (requested,), is_write=False)
        with authorized_host_file(
            requested,
            purpose="publication",
            replaced="The file is no longer the one its path named",
            policy=policy,
            projection=self.projection,
            compiled=self.compiled,
            constructor_roots=self.constructor_roots,
            revision=policy,
            ownership=self.compiled.ownership,
            approved_earlier=False,
        ) as (target, route):
            actual_path = target.actual_path(route)
            require_published_storage(profile, path, (actual_path,), is_write=False)
            return PreparedPublicationFile(
                canonical_path=actual_path,
                name=Path(path).name,
                content=target.read_bytes(route, limit=sys.maxsize),
                media_type=MediaType(guess_type(path)[0] or "application/octet-stream"),
                location=submitted_location(target.identity, self.projection),
            )


async def host_context_files(
    runtime: ContextPythonRuntimeFactory, context_id: ContextId
) -> HostContextFiles:
    """Open this Context's files and network from the Host, without its process."""

    async with runtime.coordinator.hold():
        authority = await host_file_authority_held(
            runtime, await runtime.contexts.current(context_id)
        )
        policy, filesystem = authority.policy, authority.filesystem
        compiled = authority.compiled
        network = context_task_network(
            runtime,
            policy=policy,
            filesystem=filesystem,
            boundary=authority.boundary,
            dotenv=capture_startup_task_dotenv(
                policy=policy, filesystem=filesystem, storage_profile=compiled.profile
            ),
        )
    return HostContextFiles(
        policy,
        filesystem,
        compiled,
        authority.constructor_roots,
        network,
        authority.configuration.settings.user_timezone,
    )


async def changed_context_sources(
    runtime: ContextPythonRuntimeFactory, state: ContextState
) -> tuple[ChangedSource, ...]:
    """The sources behind this Context's entries that changed since."""

    if not any(
        entry_reads(state, entry)
        for entry in maintained_entries(state.context_sections)
    ):
        return ()
    owner = state.record.context_id
    files = await host_context_files(runtime, owner)
    return await changed_sources(state, files.read_source, page_reader(files.network))


__all__ = [
    "HostContextFiles",
    "HostFileAuthority",
    "changed_context_sources",
    "context_task_network",
    "host_context_files",
    "host_file_authority_held",
    "page_reader",
]
