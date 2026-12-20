"""Read the current version of a Context's sources with the Context's authority."""

import sys
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import ModuleType

from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.source_version import SourceRead, SourceVersion
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.bootstrap.context_python_execution import ContextPythonRuntimeFactory
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_root,
)
from perdura.infra.runtime.context_live_permissions import RunLivePermissionFactory
from perdura.infra.runtime.execution.context_network_admission import (
    ContextNetworkAdmission,
)
from perdura.infra.runtime.execution.process_environment_preparation import (
    capture_startup_task_dotenv,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.host_file_read import authorized_host_file
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.infra.runtime.source_reconciliation import (
    PAGE_CHECK_SECONDS,
    ReadFile,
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
from perdura.primitive.identities import ContextId


def context_task_network(
    runtime: ContextPythonRuntimeFactory,
    *,
    policy: CurrentFilePolicy,
    filesystem: ContextFilesystemProjection,
    boundary: ResolvedProcessBoundary,
    dotenv: CapturedTaskDotenv,
) -> TaskEgressAuthority:
    """The network route this Context's own code uses."""

    return TaskEgressAuthority(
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


def page_reader(
    runtime: ContextPythonRuntimeFactory,
    context_id: ContextId,
    network: TaskEgressAuthority,
) -> ReadPage:
    """Ask a page for its version under the Context's permissions.

    It never asks a person: a page the Context may not read now cannot be
    checked.
    """

    permissions = RunLivePermissionFactory(
        runtime.contexts,
        runtime.configurations,
        runtime.coordinator,
        runtime.authorities.filesystems,
    ).for_context(context_id)
    egress = network.with_admission(
        ContextNetworkAdmission(
            context_id=context_id,
            approval_grants=runtime.approval_grants,
            contexts=runtime.contexts,
            live_permissions=permissions,
            resource_is_open=lambda: True,
        )
    )

    async def read(source: SourceRead) -> SourceVersion | None:
        # The Web plugin owns HTTP, and is first needed by a page that was read.
        pages: ModuleType = import_module("perdura.plugins.builtin.web.source_version")
        try:
            return await pages.current_page_version(
                source, egress, timeout_seconds=PAGE_CHECK_SECONDS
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
    runtime: ContextPythonRuntimeFactory, state: ContextState
) -> HostFileAuthority:
    """Read the Context's current file authority without its process.

    The caller holds the admission coordinator.
    """

    root = runtime.instance_root
    context_id = state.record.context_id
    runtime_root = context_runtime_root(root, context_id)
    environment_root = context_environment_root(root, context_id)
    media_inputs_root = context_media_inputs_root(root, context_id)
    policy = await runtime.configurations.runtime_file_policy(state)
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


async def _host_readers(
    runtime: ContextPythonRuntimeFactory, context_id: ContextId
) -> tuple[ReadFile, ReadPage]:
    """Read this Context's files and pages from the Host, without its process."""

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

    def read_file(path: str) -> bytes:
        with authorized_host_file(
            path,
            purpose="source-version",
            replaced="The file is no longer the source it was named by",
            policy=policy,
            projection=filesystem,
            compiled=compiled,
            constructor_roots=authority.constructor_roots,
            revision=policy,
        ) as (target, route):
            return target.read_bytes(route, limit=sys.maxsize)

    return read_file, page_reader(runtime, context_id, network)


async def changed_context_sources(
    runtime: ContextPythonRuntimeFactory, state: ContextState
) -> tuple[ChangedSource, ...]:
    """The sources behind this Context's entries that changed since."""

    if not any(
        entry_reads(state, entry)
        for entry in maintained_entries(state.context_sections)
    ):
        return ()
    read_file, read_page = await _host_readers(runtime, state.record.context_id)
    return await changed_sources(state, read_file, read_page)


__all__ = [
    "HostFileAuthority",
    "changed_context_sources",
    "context_task_network",
    "host_file_authority_held",
    "page_reader",
]
