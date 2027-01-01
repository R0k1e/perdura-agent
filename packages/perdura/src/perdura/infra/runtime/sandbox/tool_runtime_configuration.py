from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import anyio
from anyio.to_thread import run_sync
from perdura.abi.execution.context import FilesystemDirectoryPort
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.network import (
    NetworkEgressPort,
    TaskSessionControlledEgressRoute,
    TaskSessionNetworkRoutes,
)
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
    compose_task_process_environment,
    require_caller_environment_names,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import AppPortOperationOrigin
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.network_permission import OngoingOperationEgressPort
from perdura.abi.plugin.shell_runtime import (
    AgentShellLaunchOwner,
    ShellCommandOutcomeUnknown,
    ShellLaunchOwner,
)
from perdura.infra.persistence.context.layout import context_runtime_cache_key
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.infra.process.process_broker import ProcessStartUnanswered
from perdura.infra.process.protocol import ManagedProcessKind
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.process_scratch import ProcessScratch
from perdura.infra.runtime.sandbox.boundary_sandbox import BoundarySandbox
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    NativeFilesystemViewUnavailable,
)
from perdura.infra.runtime.sandbox.native_seccomp import native_seccomp_launch
from perdura.infra.runtime.sandbox.network_egress import (
    TaskEgressAuthority,
    TaskSessionEgressRouter,
)
from perdura.infra.runtime.sandbox.network_gateway import (
    TaskNetworkGateway,
    TaskNetworkGatewayUnavailable,
    TaskSessionHttpEgressProxy,
)
from perdura.infra.runtime.sandbox.one_shot import ManagedOneShotShellProcess
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeLease,
    ProcessHomeRegistry,
)
from perdura.infra.runtime.sandbox.shell import PersistentShell
from perdura.infra.runtime.sandbox.subprocess_launcher import (
    ProcessSpawnDenied,
    SandboxSubprocessKind,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    ABSENT_DESCRIPTOR,
    NamespaceCredential,
)
from perdura.infra.runtime.sandbox.task_session_namespaces import TaskSessionNamespaces
from perdura.primitive.identities import ContextId, OperationId, RunId


def shell_execution_credential(*, persistent: bool) -> NamespaceCredential:
    """The actual final principal selected by the Shell launch boundary.

    A one-shot command is elevated only where the Task user namespace maps root,
    which the namespace constructor does for a uid-0 Host alone. A non-root
    Host's namespace maps its own uid, so the constructor keeps the ordinary
    bwrap profile, which grants Task code no capability; an elevated render
    there would ask bwrap and setpriv for capabilities that profile refuses.
    """
    if persistent or os.getuid() != 0:
        return NamespaceCredential.ORDINARY
    return NamespaceCredential.ELEVATED


def _shell_resource_owner(context_id: ContextId, run_id: RunId | None) -> str:
    return sha256(json.dumps((str(context_id), run_id)).encode()).hexdigest()


async def open_persistent_shell_session(
    *,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    workdir: Path,
    shared_dir: Path | None,
    context_id: ContextId,
    owner: ShellLaunchOwner,
    process_boundary: ResolvedProcessBoundary,
    sandbox_profile: SandboxProfile,
    filesystem_plan: ExecutionFilesystemPlan,
    launch_directory: FilesystemDirectoryPort,
    task_dotenv: CapturedTaskDotenv,
    process_home_registry: ProcessHomeRegistry,
    process_scratch: ProcessScratch,
    context_runtime_cache: CacheArea,
    network_egress: NetworkEgressPort | None = None,
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...] = (),
    start_cwd: Path | None = None,
    process_registry: ProcessRegistry | None = None,
    initial_operation_id: OperationId | None = None,
) -> PersistentShell:
    await run_sync(launch_directory.require_current)
    if sandbox_profile != filesystem_plan.profile:
        raise PermissionError("Shell profile differs from its compiled filesystem plan")
    sandbox_profile = filesystem_plan.profile
    credential = shell_execution_credential(persistent=True)
    if isinstance(owner, AgentShellLaunchOwner):
        runtime_identity = _shell_resource_owner(context_id, owner.run_id)
    else:
        origin_key = (
            ("app", str(owner.call_id))
            if isinstance(owner, AppPortOperationOrigin)
            else (str(owner.subscription_id), str(owner.fired_message_id))
        )
        runtime_identity = sha256(
            json.dumps((str(context_id), *origin_key)).encode()
        ).hexdigest()
    # Long-lived boundary sandbox: spawn → hold → tear down on close.
    # ``start_cwd`` restores a session's working directory across a sandbox
    # restart; it drives both the bwrap ``--chdir`` target and the subprocess
    # cwd so the boundary and the directory stay consistent. Defaults to workdir.
    resolved_start_cwd = Path(launch_directory.canonical_path)
    try:
        namespaces = await _open_session_namespaces(
            context_id=context_id,
            context_runtime_cache=context_runtime_cache,
            runtime_identity=runtime_identity,
            process_boundary=process_boundary,
            sandbox_profile=sandbox_profile,
            process_home_registry=process_home_registry,
            process_scratch=process_scratch,
            network_egress=network_egress,
            task_session_controlled_routes=task_session_controlled_routes,
            process_registry=process_registry,
            filesystem_plan=filesystem_plan,
            launch_directory=launch_directory,
        )
    except PermissionError as exc:
        raise PermissionError(
            "tool_runtime_configuration.py:open_persistent_shell_session: "
            "Host Shell namespace acquisition failed; "
            f"runtime_identity={runtime_identity!r} profile_id={sandbox_profile.profile_id!r} "
            f"process_mode={sandbox_profile.process_mode.value!r} cause={exc}"
        ) from exc
    gateway = namespaces.gateway
    try:
        sandbox = BoundarySandbox(
            kind=SandboxSubprocessKind.SHELL,
            base_cmd=("bash", "--norc", "--noprofile"),
            workdir=workdir,
            runtime_identity=runtime_identity,
            process_boundary=process_boundary,
            sandbox_profile=sandbox_profile,
            chdir=resolved_start_cwd,
            joined_network_namespace=gateway is not None,
            resolver_file=None if gateway is None else gateway.resolver_file,
            credential=credential,
            file_bindings=namespaces.filesystem.file_bindings,
            file_denial_masks=namespaces.filesystem.file_denial_masks,
            cwd_descriptor=_cwd_descriptor(namespaces),
            http_egress_proxy_port=namespaces.http_egress_proxy_port,
        )
        isolated_cmd = sandbox.isolated_cmd()
    except PermissionError as exc:
        await namespaces.aclose()
        # A boundary that allows no process keeps its own Agent sentence.
        refusal = (
            ProcessSpawnDenied
            if isinstance(exc, ProcessSpawnDenied)
            else PermissionError
        )
        raise refusal(
            "tool_runtime_configuration.py:open_persistent_shell_session: "
            "Host Shell process authorization failed; "
            f"runtime_identity={runtime_identity!r} profile_id={sandbox_profile.profile_id!r} "
            f"process_mode={sandbox_profile.process_mode.value!r} cause={exc}"
        ) from exc
    except BaseException:
        await namespaces.aclose()
        raise
    try:
        shell = PersistentShell(
            host_environment=host_environment,
            host_execution=host_execution,
            task_dotenv=task_dotenv,
            bwrap_cmd=isolated_cmd,
            registry=process_registry,
            namespaces=namespaces,
            isolation_released=process_boundary.isolation_released,
        )
    except BaseException:
        with anyio.CancelScope(shield=True):
            await namespaces.aclose()
        raise
    try:
        if initial_operation_id is not None:
            shell.begin_network_invocation(str(initial_operation_id))
        await shell.start_ready(str(resolved_start_cwd))
    except BaseException:
        with anyio.CancelScope(shield=True):
            await shell.stop()
        raise
    return shell


@contextmanager
def _a_command_that_may_have_run() -> Iterator[None]:
    """State an unanswered start as unknown when the command may have run."""

    try:
        yield
    except ProcessStartUnanswered as error:
        if not error.may_have_run:
            raise
        raise ShellCommandOutcomeUnknown(
            f"its start got no answer within {LAUNCH_BACKSTOP_SECONDS:g} seconds"
        ) from error


async def open_one_shot_shell_process(
    *,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    process_home_registry: ProcessHomeRegistry,
    process_scratch: ProcessScratch,
    context_runtime_cache: CacheArea,
    workdir: Path,
    shared_dir: Path | None,
    context_id: ContextId,
    run_id: RunId | None,
    process_boundary: ResolvedProcessBoundary,
    sandbox_profile: SandboxProfile,
    filesystem_plan: ExecutionFilesystemPlan,
    launch_directory: FilesystemDirectoryPort,
    task_dotenv: CapturedTaskDotenv,
    process_registry: ProcessRegistry | None = None,
    network_egress: NetworkEgressPort | None = None,
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...] = (),
    command: tuple[str, ...],
    cwd: Path,
    environment: dict[str, str],
    operation_id: str,
    http_egress: bool = False,
) -> ManagedOneShotShellProcess:
    """Start one exact command in the Task boundary, without a live bash session."""
    runtime_identity = _shell_resource_owner(context_id, run_id)
    await run_sync(launch_directory.require_current)
    if sandbox_profile != filesystem_plan.profile:
        raise PermissionError("Shell profile differs from its compiled filesystem plan")
    sandbox_profile = filesystem_plan.profile
    credential = shell_execution_credential(persistent=False)

    if process_registry is None:
        raise RuntimeError("one-shot shell process requires a process registry")
    require_caller_environment_names(
        environment,
        source="one-shot shell invocation environment",
    )
    namespaces = await _open_session_namespaces(
        context_id=context_id,
        context_runtime_cache=context_runtime_cache,
        runtime_identity=runtime_identity,
        process_boundary=process_boundary,
        sandbox_profile=sandbox_profile,
        process_home_registry=process_home_registry,
        process_scratch=process_scratch,
        network_egress=network_egress,
        task_session_controlled_routes=task_session_controlled_routes,
        process_registry=process_registry,
        http_egress=http_egress,
        filesystem_plan=filesystem_plan,
        launch_directory=launch_directory,
    )
    try:
        namespaces.begin_network_invocation(operation_id)
        # The command runs on after its call has returned: while the code that
        # started it is live, its traffic asks through its own Operation.
        if isinstance(network_egress, OngoingOperationEgressPort):
            network_egress = network_egress.for_operation(operation_id)
        if network_egress is not None:
            namespaces.refresh_network_egress(network_egress)
    except BaseException:
        namespaces.close_network_invocation(operation_id)
        await namespaces.aclose()
        raise
    try:
        sandbox = BoundarySandbox(
            kind=SandboxSubprocessKind.SHELL_ONE_SHOT,
            base_cmd=command,
            workdir=workdir,
            runtime_identity=runtime_identity,
            process_boundary=process_boundary,
            sandbox_profile=sandbox_profile,
            chdir=Path(launch_directory.canonical_path),
            joined_network_namespace=namespaces.gateway is not None,
            credential=credential,
            file_bindings=namespaces.filesystem.file_bindings,
            file_denial_masks=namespaces.filesystem.file_denial_masks,
            cwd_descriptor=_cwd_descriptor(namespaces),
            http_egress_proxy_port=namespaces.http_egress_proxy_port,
            resolver_file=(
                None if namespaces.gateway is None else namespaces.gateway.resolver_file
            ),
        )
        namespaces.require_current()
        isolated = sandbox.isolated_cmd()
        process_environment = build_task_process_environment(
            host_environment=host_environment,
            host_execution=host_execution,
            task_dotenv=task_dotenv,
            workdir=launch_directory.canonical_path,
            runtime={
                "TERM": "xterm-256color",
                "LC_ALL": "C",
                **namespaces.runtime_environment,
            },
            isolation_released=process_boundary.isolation_released,
            guarantee_executables=True,
            invocation=environment,
        )
        with (
            _a_command_that_may_have_run(),
            native_seccomp_launch(
                namespaces.wrap_with_credential(isolated, credential=credential)
            ) as (launch_argv, seccomp_descriptors),
        ):
            process = await ManagedProcess.spawn(
                launch_argv,
                kind=ManagedProcessKind.SHELL,
                cwd_descriptor=namespaces.filesystem.cwd_descriptor,
                env=process_environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                new_session=True,
                registry=process_registry,
                pass_fds=(*namespaces.pass_fds, *seccomp_descriptors),
            )
    except BaseException:
        namespaces.close_network_invocation(operation_id)
        await namespaces.aclose()
        raise
    return ManagedOneShotShellProcess(
        process,
        cleanup=namespaces.aclose,
        close_network=namespaces.close_network_invocation,
    )


async def open_external_shell_process(
    *,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    process_registry: ProcessRegistry,
    command: tuple[str, ...],
    workdir: Path,
    cwd: Path,
    context_id: ContextId,
    run_id: RunId | None,
    process_boundary: ResolvedProcessBoundary,
    sandbox_profile: SandboxProfile,
    filesystem_plan: ExecutionFilesystemPlan,
    launch_directory: FilesystemDirectoryPort,
    task_dotenv: CapturedTaskDotenv,
    shared_dir: Path | None,
    network_egress: NetworkEgressPort | None,
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...],
    environment: dict[str, str],
    operation_id: str,
    http_egress: bool = False,
) -> ManagedOneShotShellProcess:
    """Start one approved command as the Host identity, root on a root Host.

    `shell.external` runs outside the Task's Seatbelt or bwrap boundary and
    its namespaces, so the command may establish its own sandbox. It keeps
    the admitted working directory handle and the Host's startup environment
    policy; the Task boundary facts the one-shot port carries do not apply.
    """
    del (
        workdir,
        cwd,
        context_id,
        run_id,
        process_boundary,
        task_dotenv,
        shared_dir,
        network_egress,
        task_session_controlled_routes,
        operation_id,
        http_egress,
    )
    if os.name != "posix":
        raise PermissionError("shell.external requires a POSIX Host identity")
    await run_sync(launch_directory.require_current)
    if sandbox_profile != filesystem_plan.profile:
        raise PermissionError("Shell profile differs from its compiled filesystem plan")
    require_caller_environment_names(
        environment,
        source="external shell invocation environment",
    )
    process_environment = compose_task_process_environment(
        snapshot=host_environment,
        policy=host_execution,
        invocation=environment,
        runtime={},
        guarantee_executables=True,
    )
    with (
        _a_command_that_may_have_run(),
        launch_directory.borrow_descriptor() as cwd_descriptor,
    ):
        process = await ManagedProcess.spawn(
            command,
            kind=ManagedProcessKind.SHELL,
            cwd_descriptor=cwd_descriptor,
            env=process_environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            new_session=True,
            registry=process_registry,
        )
    return ManagedOneShotShellProcess(process)


async def _open_session_namespaces(
    *,
    context_id: ContextId,
    runtime_identity: str,
    process_boundary: ResolvedProcessBoundary,
    sandbox_profile: SandboxProfile,
    process_home_registry: ProcessHomeRegistry,
    process_scratch: ProcessScratch,
    context_runtime_cache: CacheArea,
    network_egress: NetworkEgressPort | None,
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...],
    process_registry: ProcessRegistry | None,
    filesystem_plan: ExecutionFilesystemPlan,
    launch_directory: FilesystemDirectoryPort,
    http_egress: bool = False,
) -> TaskSessionNamespaces:
    cache_hold = ExitStack()
    try:
        entry = cache_hold.enter_context(
            context_runtime_cache.hold(
                context_runtime_cache_key(context_id),
                build=Path.mkdir,
                verify=Path.is_dir,
            )
        )
        runtime_sources = tuple(
            source
            for source in filesystem_plan.sources.bindings
            if source.identity.namespace is FilesystemNamespace.TASK
            and source.identity.owner_context_id == context_id
            and source.identity.path == "/runtime"
        )
        if len(runtime_sources) != 1 or not runtime_sources[
            0
        ].native_root.is_relative_to(entry):
            raise PermissionError(
                "Shell runtime source is outside its Context cache entry"
            )
        namespaces = await _open_session_network_namespaces(
            runtime_identity=runtime_identity,
            process_boundary=process_boundary,
            sandbox_profile=sandbox_profile,
            process_home_registry=process_home_registry,
            process_scratch=process_scratch,
            network_egress=network_egress,
            task_session_controlled_routes=task_session_controlled_routes,
            process_registry=process_registry,
            http_egress=http_egress,
        )
        namespaces = replace(namespaces, runtime_cache_hold=cache_hold)
    except BaseException:
        cache_hold.close()
        raise
    filesystem: NativeFilesystemLaunchLease | None = None
    try:
        filesystem = NativeFilesystemLaunchLease.acquire(
            sources=filesystem_plan.sources,
            bindings=filesystem_plan.bindings,
            profile=filesystem_plan.profile,
            process_home_lease=namespaces.process_home,
            constructor_private_tmp=(
                process_boundary.kind is ProcessBoundaryKind.BWRAP
                and not process_boundary.isolation_released
            ),
            launch_directory=launch_directory,
        )
        return namespaces.with_filesystem(filesystem, process_boundary=process_boundary)
    except BaseException:
        if filesystem is not None:
            filesystem.close()
        with anyio.CancelScope(shield=True):
            await namespaces.aclose()
        raise


def _cwd_descriptor(namespaces: TaskSessionNamespaces) -> int:
    namespaces.require_current()
    descriptor = namespaces.filesystem.cwd_bind_descriptor
    if descriptor is None:
        raise NativeFilesystemViewUnavailable(
            "Shell cwd has no held compiled projection"
        )
    return descriptor


async def _open_session_network_namespaces(
    *,
    runtime_identity: str,
    process_boundary: ResolvedProcessBoundary,
    sandbox_profile: SandboxProfile,
    process_home_registry: ProcessHomeRegistry,
    process_scratch: ProcessScratch,
    network_egress: NetworkEgressPort | None,
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...],
    process_registry: ProcessRegistry | None,
    http_egress: bool = False,
) -> TaskSessionNamespaces:
    """Acquire every namespace this session's processes must enter.

    Acquisition is all-or-nothing: a gateway that cannot start releases the
    copy-on-write home lease it was about to be created inside, so a failed
    session leaves no namespace behind for a later one to inherit.
    """

    lease = await _acquire_process_home(
        runtime_identity=runtime_identity,
        sandbox_profile=sandbox_profile,
        process_home_registry=process_home_registry,
    )
    if not _gateway_is_available(process_boundary, network_egress):
        if (
            (task_session_controlled_routes or http_egress)
            and network_egress is not None
            and ProcessBoundaryGuarantee.NETWORK_ISOLATION
            in process_boundary.guarantees
        ):
            authority = _require_task_egress(
                network_egress, runtime_identity=runtime_identity
            )
            router = TaskSessionEgressRouter(
                task_egress=authority,
                routes=TaskSessionNetworkRoutes(
                    controlled=task_session_controlled_routes
                ),
            )
            proxy = TaskSessionHttpEgressProxy(egress=router)
            try:
                await proxy.start()
            except BaseException:
                await proxy.aclose()
                if lease is not None:
                    await lease.release()
                raise
            return TaskSessionNamespaces(
                process_home=lease,
                http_egress_proxy=proxy,
                egress_router=router,
                network_injections=tuple(
                    route.task_destination for route in task_session_controlled_routes
                ),
            )
        if task_session_controlled_routes:
            if lease is not None:
                await lease.release()
            raise TaskNetworkGatewayUnavailable(
                "tool_runtime_configuration.py:_open_session_namespaces: a "
                "controlled Host route requires a transparent Task network "
                f"gateway; runtime_identity={runtime_identity!r} "
                f"routes={len(task_session_controlled_routes)}"
            )
        return TaskSessionNamespaces(process_home=lease)
    authority = _require_task_egress(network_egress, runtime_identity=runtime_identity)
    egress = TaskSessionEgressRouter(
        task_egress=authority,
        routes=TaskSessionNetworkRoutes(controlled=task_session_controlled_routes),
    )
    gateway = TaskNetworkGateway(
        scratch=process_scratch,
        runtime_identity=runtime_identity,
        egress=egress,
        host_loopback=egress.for_host_loopback(),
        task_network=authority.task_network,
        user_namespace_fd=(
            ABSENT_DESCRIPTOR if lease is None else lease.user_namespace_fd
        ),
        mount_namespace_fd=(
            ABSENT_DESCRIPTOR if lease is None else lease.mount_namespace_fd
        ),
        process_registry=process_registry,
    )
    try:
        await gateway.start()
    except BaseException:
        await gateway.aclose()
        if lease is not None:
            await lease.release()
        raise
    return TaskSessionNamespaces(
        process_home=lease,
        gateway=gateway,
        egress_router=egress,
        network_injections=tuple(
            route.task_destination for route in task_session_controlled_routes
        ),
    )


def _gateway_is_available(
    process_boundary: ResolvedProcessBoundary,
    network_egress: NetworkEgressPort | None,
) -> bool:
    """Whether this Host can hold a transparent gateway for this session.

    A platform that cannot prove the gateway does not have one requested of it:
    its Shell session keeps the isolated namespace with no route at all, which
    grants strictly less than a mediated one. Only a caller that explicitly
    demands the guarantee gets the typed refusal.
    """

    if network_egress is None:
        return False
    return (
        ProcessBoundaryGuarantee.TRANSPARENT_NETWORK_GATEWAY
        in process_boundary.guarantees
    )


def _require_task_egress(
    network_egress: NetworkEgressPort | None,
    *,
    runtime_identity: str,
) -> TaskEgressAuthority:
    """The Task's own egress authority, which owns its network environment too.

    A gateway carries a Task's authorized flows out and publishes the route back
    into that Task's own network environment, so the port it is given has to be
    the one that owns both. Any other egress port would leave the Task-local
    route unowned while looking like it was wired.
    """

    if isinstance(network_egress, TaskEgressAuthority):
        return network_egress
    raise ValueError(
        "tool_runtime_configuration.py:_require_task_egress: a transparent "
        "gateway needs this Task's own egress authority; "
        f"expected={TaskEgressAuthority.__name__} "
        f"actual={type(network_egress).__name__} runtime_identity={runtime_identity!r}"
    )


async def _acquire_process_home(
    *,
    runtime_identity: str,
    sandbox_profile: SandboxProfile,
    process_home_registry: ProcessHomeRegistry,
) -> ProcessHomeLease | None:
    process_home = sandbox_profile.process_home
    if process_home is None:
        return None
    return await process_home_registry.acquire(
        runtime_identity=runtime_identity,
        process_home=process_home,
        profile=sandbox_profile,
    )
