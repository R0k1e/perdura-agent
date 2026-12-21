"""Real Seatbelt network boundaries and live Host-side network policy.

Explicit raw-process profiles prove enabled loopback connectivity and disabled
Python/bootstrap connectivity. Host-side tools use the current network switch
and approval policy: enabled networking ignores legacy endpoint rules, while a
disabled network names the exact destination needing approval or refuses under
never. Controlled routes, proxy transport and the shared-loopback exposure are
verified against real local services.
"""

from __future__ import annotations

import asyncio
import platform
import shutil
import socket
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path

import anyio
import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.instance_cache import instance_cache_for_tests
from helpers.native_shell_launch import native_shell_launch
from helpers.network_object_admission import endpoint_authority, endpoint_rule
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkHttpRequestHead,
    TaskEgressUpstreamProxy,
    TaskSessionControlledEgressRoute,
    network_body,
)
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.execution.sandbox import ProcessMode, SandboxProfile
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.permission import ObjectPermissionRule, PermissionLevel
from perdura.abi.plugin.permission_refusal import (
    DeniedPermissionRefusal,
    UnavailablePermissionRefusal,
)
from perdura.abi.plugin.shell_runtime import AgentShellLaunchOwner
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_runtime_cache_key,
)
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.runtime.sandbox.boundary_violation import detect_boundary_violation
from perdura.infra.runtime.sandbox.network_egress import (
    TaskEgressAuthority,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    ProcessBoundaryResolver,
    resolve_host_execution_policy,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.process_launch import resolve_python_runtime_ro_paths
from perdura.infra.runtime.sandbox.shell import PersistentShell, ShellInvocation
from perdura.infra.runtime.sandbox.subprocess_launcher import (
    SandboxSubprocessKind,
    build_isolated_subprocess_cmd,
)
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    open_persistent_shell_session,
)
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.primitive.identities import ContextId, RunId

_sandbox_exec = shutil.which("sandbox-exec")
_seatbelt_required = pytest.mark.skipif(
    platform.system() != "Darwin" or _sandbox_exec is None,
    reason="the shared-loopback Task network environment is the Seatbelt realization",
)

_EXTERNAL_ADDRESS = ("1.1.1.1", 443)
_CONTEXT_ID = ContextId("context-network-environment")
_RUN_ID = RunId("run-network-environment")
_RUNTIME_IDENTITY = derive_run_runtime_identity(_CONTEXT_ID, _RUN_ID, 1)
_BANNER = b"task-local-service"

# One child that asks the kernel every question at once and prints the answers.
# Each answer is either `ok`/`reached` or `denied:<errno>`, so a refusal is
# distinguishable from a service that simply is not there.
_NETWORK_PROBE = """
import socket
import sys

answers = {}
port = 0
listener = socket.socket()
try:
    listener.bind(("127.0.0.1", 0))
    port = int(listener.getsockname()[1])
    answers["bind"] = "ok"
except OSError as error:
    answers["bind"] = f"denied:{error.errno}"
if port:
    try:
        listener.listen(8)
        answers["listen"] = "ok"
    except OSError as error:
        answers["listen"] = f"denied:{error.errno}"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5.0):
            answers["connect_task_local"] = "ok"
    except OSError as error:
        answers["connect_task_local"] = f"denied:{error.errno}"
    try:
        with socket.create_connection(("localhost", port), timeout=5.0):
            answers["connect_by_name"] = "ok"
    except OSError as error:
        answers["connect_by_name"] = f"denied:{error.errno}"
try:
    with socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5.0):
        answers["connect_external"] = "reached"
except OSError as error:
    answers["connect_external"] = f"denied:{error.errno}"
sys.stdout.write("\\n".join(f"{name}={value}" for name, value in answers.items()))
"""


# A bind the profile does not admit, left unhandled, which is the shape an
# Agent's own program has when it does not expect the boundary to be there.
_UNHANDLED_BIND = """
import socket

listener = socket.socket()
listener.bind(("0.0.0.0", 8080))
"""


def _seatbelt_boundary() -> ResolvedProcessBoundary:
    if _sandbox_exec is None:
        raise RuntimeError("sandbox-exec is required for this boundary")
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.SEATBELT,
        executable=Path(_sandbox_exec),
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
            ProcessBoundaryGuarantee.RESOURCE_LIMITS,
            ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
            ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
            ProcessBoundaryGuarantee.NETWORK_ISOLATION,
        ),
    )


async def _confined_command(
    workdir: Path,
    *,
    kind: SandboxSubprocessKind,
    process_registry: ProcessRegistry,
    base_cmd: tuple[str, ...] | None = None,
    network: bool = False,
) -> tuple[str, ...]:
    workdir.mkdir(parents=True, exist_ok=True)
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    return tuple(
        build_isolated_subprocess_cmd(
            kind=kind,
            base_cmd=base_cmd
            or (
                sys.executable,
                "-c",
                _NETWORK_PROBE,
                _EXTERNAL_ADDRESS[0],
                str(_EXTERNAL_ADDRESS[1]),
            ),
            workdir=workdir,
            runtime_identity=_RUNTIME_IDENTITY,
            process_boundary=_seatbelt_boundary(),
            sandbox_profile=SandboxProfile(
                profile_id=_RUNTIME_IDENTITY,
                network=network,
                file_read_roots=(str(workdir),),
                file_write_roots=(str(workdir),),
                process_mode=ProcessMode.ALLOW,
            ),
            extra_ro_paths=tuple(str(path) for path in runtime_paths),
        )
    )


async def _run_confined(
    workdir: Path,
    *,
    kind: SandboxSubprocessKind,
    process_registry: ProcessRegistry,
    network: bool = False,
) -> dict[str, str]:
    command = await _confined_command(
        workdir, kind=kind, process_registry=process_registry, network=network
    )
    process = await ManagedProcess.spawn(
        command,
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        env=subprocess_environment(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output = await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await process.finalize()
    decoded = output.stdout.decode("utf-8", errors="replace")
    if output.returncode != 0:
        raise AssertionError(
            "the confined probe did not complete; "
            f"returncode={output.returncode} "
            f"stderr={output.stderr.decode('utf-8', errors='replace')[:2048]!r}"
        )
    return dict(line.split("=", 1) for line in decoded.splitlines() if "=" in line)


@pytest.mark.asyncio
@_seatbelt_required
async def test_host_default_login_shell_reads_system_profile_without_denial(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """A Host-default login Shell must not be interrupted by the Task boundary.

    This is the real public Shell-session regression for the reported
    `/etc/profile` permission request. The Host-like Shell contract requires
    the command to complete without boundary stderr.
    """

    workdir = tmp_path / "host-like-shell"
    workdir.mkdir(parents=True, exist_ok=True)
    snapshot = real_host_execution_snapshot()
    boundary = _seatbelt_boundary()
    policy = resolve_host_execution_policy(HostExecutionPolicy(), boundary)
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    _shell_runtime_cache = instance_cache_for_tests().area(CONTEXT_RUNTIME_CACHE_AREA)
    with (
        _shell_runtime_cache.hold(
            context_runtime_cache_key(_CONTEXT_ID), build=Path.mkdir, verify=Path.is_dir
        ) as _shell_runtime_root,
        native_shell_launch(
            workdir=workdir,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            host_environment=snapshot,
            host_execution=policy,
            runtime_ro_paths=runtime_paths,
            runtime_root=_shell_runtime_root,
        ) as launch,
    ):
        async with AsyncExitStack() as cleanup:
            process_home_registry = ProcessHomeRegistry(process_registry)
            cleanup.push_async_callback(process_home_registry.aclose)
            shell = await open_persistent_shell_session(
                host_environment=snapshot,
                host_execution=policy,
                workdir=workdir,
                shared_dir=None,
                context_id=_CONTEXT_ID,
                owner=AgentShellLaunchOwner(_RUN_ID),
                process_boundary=boundary,
                sandbox_profile=launch.plan.profile,
                filesystem_plan=launch.plan,
                launch_directory=launch.directory,
                task_dotenv=launch.task_dotenv,
                process_home_registry=process_home_registry,
                process_registry=process_registry,
                process_scratch=process_scratch_for_tests(),
                context_runtime_cache=_shell_runtime_cache,
            )
            cleanup.push_async_callback(shell.stop)
            results = tuple(
                [
                    await shell.execute(
                        (shell_name, "-lc", "printf host-login-ok"),
                        timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                    )
                    for shell_name in ("bash", "zsh")
                ]
            )
            host_write_result = await shell.execute(
                ("bash", "-lc", 'printf blocked > "$HOME/.perdura-host-like-write"'),
                timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )
            system_write_result = await shell.execute(
                (
                    "bash",
                    "-lc",
                    f"printf blocked > /etc/{tmp_path.name}-perdura-host-like-write",
                ),
                timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )

    for result in results:
        assert result.exit_code == 0
        assert result.stdout == "host-login-ok"
        assert result.stderr == ""
    assert host_write_result.exit_code != 0
    assert "Operation not permitted" in host_write_result.stderr
    assert not (Path(snapshot.mapping()["HOME"]) / ".perdura-host-like-write").exists()
    assert system_write_result.exit_code != 0
    assert "Operation not permitted" in system_write_result.stderr
    assert not Path(f"/etc/{tmp_path.name}-perdura-host-like-write").exists()


@pytest.mark.asyncio
@_seatbelt_required
async def test_enabled_network_admits_the_shared_loopback(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The whole macOS realization, answered by the kernel rather than a string.

    An explicitly enabled network profile admits bind, listen and connect
    over the shared loopback; this does not promise network isolation.
    """

    answers = await _run_confined(
        tmp_path / "shell",
        kind=SandboxSubprocessKind.SHELL,
        process_registry=process_registry,
        network=True,
    )

    assert answers["bind"] == "ok"
    assert answers["listen"] == "ok"
    assert answers["connect_task_local"] == "ok"
    assert answers["connect_by_name"] == "ok"


@pytest.mark.asyncio
@_seatbelt_required
async def test_task_python_is_admitted_into_no_network_environment(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """A raw socket stays refused to the Task Python process on this platform.

    The Task Python process reaches the network only through the typed
    boundary, so the rule pair that admits a Task's commands is not rendered
    for it and the kernel refuses the bind.
    """

    answers = await _run_confined(
        tmp_path / "bootstrap",
        kind=SandboxSubprocessKind.BOOTSTRAP,
        process_registry=process_registry,
    )

    assert answers["bind"].startswith("denied"), (
        "the Task Python process must not bind a socket of its own; "
        f"answer={answers['bind']!r}"
    )
    assert answers["connect_external"].startswith("denied")


@pytest.mark.asyncio
@_seatbelt_required
async def test_a_kernel_refused_bind_reaches_the_agent_explained(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The real refusal, read by the real detector.

    The kernel refuses before this runtime observes anything, so what an Agent
    would otherwise be handed is the bare errno below. The pattern the detector
    recognises is therefore this exact stderr rather than one a test invented,
    and what it produces names the boundary and what that boundary admits.
    """

    workdir = tmp_path / "refused"
    command = await _confined_command(
        workdir,
        kind=SandboxSubprocessKind.BOOTSTRAP,
        base_cmd=(sys.executable, "-c", _UNHANDLED_BIND),
        process_registry=process_registry,
    )
    process = await ManagedProcess.spawn(
        command,
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        env=subprocess_environment(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output = await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await process.finalize()
    decoded = output.stderr.decode("utf-8", errors="replace")

    assert output.returncode != 0
    assert "Operation not permitted" in decoded

    fields = detect_boundary_violation(
        exit_code=output.returncode,
        stderr=decoded,
        writable_roots=(str(workdir),),
        cwd=str(workdir),
        process_boundary=_seatbelt_boundary(),
    )

    assert fields is not None, (
        "a kernel-refused bind must not reach the Agent as a bare errno; "
        f"stderr={decoded!r}"
    )
    guidance = fields["guidance"]
    assert isinstance(guidance, str)
    assert "seatbelt" in guidance
    assert "localhost" in guidance
    assert fields["denied_path"] is None


# ── The Agent-visible half: what this platform must answer identically ────────


# The service an Agent starts and then reaches by name from another tool. It
# counts what it served, so what the Host reached is the Task's own process
# rather than any listener that happens to hold the port. It announces that it
# listens by creating a file rather than by answering a probe, because a probe
# would be one of the connections it counts.
_TASK_LOCAL_HTTP_SERVICE = """
import pathlib
import socket
import sys

banner = b"task-local-service"
response = (
    b"HTTP/1.1 200 OK\\r\\n"
    b"Content-Type: text/plain\\r\\n"
    b"Content-Length: " + str(len(banner)).encode("ascii") + b"\\r\\n"
    b"Connection: close\\r\\n\\r\\n" + banner
)

listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", 0))
listener.listen(8)
listener.settimeout(45.0)
pathlib.Path(sys.argv[2]).write_text(str(listener.getsockname()[1]), encoding="utf-8")
wanted = int(sys.argv[1])
served = 0
try:
    while served < wanted:
        connection, _address = listener.accept()
        connection.recv(4096)
        connection.sendall(response)
        connection.close()
        served += 1
except OSError:
    pass
sys.stdout.write(f"served={served}")
"""


# A Task command reaching one address of the shared loopback that the Task did
# not open: the Host's own. It reports what the kernel answered rather than
# asserting, so a refusal is distinguishable from a service that is not there.
_HOST_LOOPBACK_CLIENT = """
import socket
import sys

try:
    with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=10.0) as s:
        sys.stdout.write("reached=" + s.recv(64).decode())
except OSError as error:
    sys.stdout.write(f"denied:{error.errno}")
"""


async def _service_listening(marker: Path, serving: ShellInvocation) -> int:
    """Wait until the Task-local service reports that it listens.

    A service that exits first cannot answer at all, so its own exit code and
    stderr are the failure, not the connection refusal the Host would see next.
    """

    completion = serving.completion
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not marker.exists() or not marker.read_text(encoding="utf-8").strip():
            if completion.done():
                ended = completion.result()
                raise AssertionError(
                    "the Task-local service exited before it listened; "
                    f"exit_code={ended.exit_code!r} stderr={ended.stderr[-2048:]!r}"
                )
            await anyio.sleep(0.05)
    return int(marker.read_text(encoding="utf-8"))


@asynccontextmanager
async def _task_shell_session(
    workdir: Path,
    *,
    egress: TaskEgressAuthority,
    process_registry: ProcessRegistry,
    controlled_routes: tuple[TaskSessionControlledEgressRoute, ...] = (),
) -> AsyncIterator[PersistentShell]:
    """One real Shell session on this platform's resolved boundary.

    The same entrypoint a Task's Shell tool opens, so a service started through
    it is started the way an Agent starts one. The Host execution policy is
    resolved against the boundary rather than asserted, because Seatbelt proves
    no copy-on-write Host home and a profile built from an unresolved mode is
    refused before any process starts.
    """

    workdir.mkdir(parents=True, exist_ok=True)
    runtime_root = workdir / "runtime"
    runtime_root.mkdir(parents=True, exist_ok=True)
    boundary = _seatbelt_boundary()
    policy = resolve_host_execution_policy(HostExecutionPolicy(), boundary)
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    snapshot = real_host_execution_snapshot()
    _shell_runtime_cache = instance_cache_for_tests().area(CONTEXT_RUNTIME_CACHE_AREA)
    with (
        _shell_runtime_cache.hold(
            context_runtime_cache_key(_CONTEXT_ID), build=Path.mkdir, verify=Path.is_dir
        ) as _shell_runtime_root,
        native_shell_launch(
            workdir=workdir,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            host_environment=snapshot,
            host_execution=policy,
            runtime_ro_paths=runtime_paths,
            runtime_root=_shell_runtime_root,
        ) as launch,
    ):
        async with AsyncExitStack() as cleanup:
            registry = ProcessHomeRegistry(process_registry)
            cleanup.push_async_callback(registry.aclose)
            shell = await open_persistent_shell_session(
                host_environment=snapshot,
                host_execution=policy,
                workdir=workdir,
                shared_dir=None,
                context_id=_CONTEXT_ID,
                owner=AgentShellLaunchOwner(_RUN_ID),
                process_boundary=boundary,
                sandbox_profile=launch.plan.profile,
                filesystem_plan=launch.plan,
                launch_directory=launch.directory,
                task_dotenv=launch.task_dotenv,
                process_home_registry=registry,
                network_egress=egress,
                task_session_controlled_routes=controlled_routes,
                process_registry=process_registry,
                process_scratch=process_scratch_for_tests(),
                context_runtime_cache=_shell_runtime_cache,
            )
            cleanup.push_async_callback(shell.stop)
            yield shell


@asynccontextmanager
async def _recording_upstream_proxy(
    origin_port: int,
) -> AsyncIterator[dict[str, object]]:
    """An operator proxy fixture that maps every request to one local origin."""

    record: dict[str, object] = {"connections": 0, "requests": []}

    async def serve(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        record["connections"] = int(record["connections"]) + 1
        request = await reader.readuntil(b"\r\n\r\n")
        requests = record["requests"]
        if not isinstance(requests, list):
            raise TypeError("proxy request record must be a list")
        requests.append(request)
        if request.startswith(b"CONNECT "):
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            origin_reader, origin_writer = await asyncio.open_connection(
                "127.0.0.1", origin_port
            )
            pumps = (
                asyncio.create_task(_copy_stream(reader, origin_writer)),
                asyncio.create_task(_copy_stream(origin_reader, writer)),
            )
            _done, pending = await asyncio.wait(
                pumps,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            origin_writer.close()
            await origin_writer.wait_closed()
        else:
            origin_reader, origin_writer = await asyncio.open_connection(
                "127.0.0.1", origin_port
            )
            origin_writer.write(request)
            await origin_writer.drain()
            writer.write(await origin_reader.read())
            await writer.drain()
            origin_writer.close()
            await origin_writer.wait_closed()
        writer.close()
        await writer.wait_closed()

    async def _copy_stream(
        source: asyncio.StreamReader,
        destination: asyncio.StreamWriter,
    ) -> None:
        while chunk := await source.read(64 * 1024):
            destination.write(chunk)
            await destination.drain()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    sockets = server.sockets
    if sockets is None or len(sockets) != 1:
        server.close()
        await server.wait_closed()
        raise AssertionError(f"expected one upstream proxy socket; got={sockets!r}")
    record["endpoint"] = f"http://127.0.0.1:{int(sockets[0].getsockname()[1])}"
    try:
        yield record
    finally:
        server.close()
        await server.wait_closed()


def _task_local(port: int) -> NetworkDestinationRequirement:
    return NetworkDestinationRequirement(
        host="localhost",
        port=port,
    )


def _network_permission(
    destination: NetworkDestinationRequirement,
) -> ObjectPermissionRule:
    # A Shell's proxied request is the same opaque Task TCP stream the Linux
    # gateway carries, so both platforms name one endpoint object for it.
    if destination.port is None:
        raise ValueError("Network authority requires a concrete allocated port")
    return endpoint_rule(destination.host, destination.port)


@pytest.mark.asyncio
@_seatbelt_required
async def test_seatbelt_shell_http_proxy_preserves_controlled_endpoint_authority(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    connections = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        await reader.readuntil(b"\r\n\r\n")
        connections += 1
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    sockets = server.sockets
    if sockets is None or len(sockets) != 1:
        raise AssertionError(f"expected one controlled origin socket; got={sockets!r}")
    port = int(sockets[0].getsockname()[1])
    destination = NetworkDestinationRequirement(host="brew.perdura.test", port=port)
    route = TaskSessionControlledEgressRoute(
        task_destination=destination,
        host_source=NetworkDestinationRequirement(host="127.0.0.1", port=port),
    )
    try:
        async with _task_shell_session(
            tmp_path / "denied",
            egress=endpoint_authority(network=False),
            process_registry=process_registry,
            controlled_routes=(route,),
        ) as denied_shell:
            denied_shell.begin_network_invocation("denied")
            denied = await denied_shell.execute(
                (
                    "curl",
                    "--fail",
                    "--silent",
                    "--show-error",
                    f"http://brew.perdura.test:{port}/",
                ),
                timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )
            denied_requests = denied_shell.close_network_invocation("denied")
        assert denied.exit_code != 0
        assert connections == 0
        assert len(denied_requests) == 1
        assert (
            denied_requests[0].requirements[0].object
            == _network_permission(destination).object
        )
        assert denied_requests[0].requirements[0].level is PermissionLevel.READ_WRITE

        async with _task_shell_session(
            tmp_path / "granted",
            egress=endpoint_authority(
                rules=(_network_permission(destination),),
            ),
            process_registry=process_registry,
            controlled_routes=(route,),
        ) as granted_shell:
            granted_shell.begin_network_invocation("granted")
            granted = await granted_shell.execute(
                (
                    "curl",
                    "--fail",
                    "--silent",
                    "--show-error",
                    f"http://brew.perdura.test:{port}/",
                ),
                timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )
            assert granted_shell.close_network_invocation("granted") == ()
        assert granted.exit_code == 0, granted.stderr
        assert granted.stdout == "ok"
        assert connections == 1
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@_seatbelt_required
async def test_seatbelt_shell_external_http_needs_the_configured_upstream_proxy(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """An authorized public Shell request reaches its origin through the route."""

    async def origin(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    origin_server = await asyncio.start_server(origin, "127.0.0.1", 0)
    origin_sockets = origin_server.sockets
    if origin_sockets is None or len(origin_sockets) != 1:
        origin_server.close()
        await origin_server.wait_closed()
        raise AssertionError(f"expected one origin socket; got={origin_sockets!r}")
    origin_port = int(origin_sockets[0].getsockname()[1])
    async with _recording_upstream_proxy(origin_port) as proxy:
        destination = NetworkDestinationRequirement(
            host="203.0.113.1",
            port=origin_port,
        )
        session_proxy_activation_route = TaskSessionControlledEgressRoute(
            task_destination=NetworkDestinationRequirement(
                host="session-proxy-activation.perdura.test",
                port=origin_port,
            ),
            host_source=NetworkDestinationRequirement(
                host="127.0.0.1",
                port=origin_port,
            ),
        )
        async with _task_shell_session(
            tmp_path / "workdir",
            egress=endpoint_authority(
                rules=(_network_permission(destination),),
                upstream_proxy=TaskEgressUpstreamProxy(endpoint=str(proxy["endpoint"])),
            ),
            process_registry=process_registry,
            controlled_routes=(session_proxy_activation_route,),
        ) as shell:
            shell.begin_network_invocation("external")
            result = await shell.execute(
                (
                    "curl",
                    "--fail",
                    "--silent",
                    "--show-error",
                    f"http://{destination.host}:{destination.port}/",
                ),
                timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )
            assert shell.close_network_invocation("external") == ()
        assert result.exit_code == 0, result.stderr
        assert result.stdout == "ok"
        assert int(proxy["connections"]) == 1
        requests = proxy["requests"]
        if (
            not isinstance(requests, list)
            or len(requests) != 1
            or not isinstance(requests[0], bytes)
        ):
            raise AssertionError(f"expected one upstream request; got={requests!r}")
        request = requests[0]
        assert request.startswith(
            f"CONNECT {destination.host}:{destination.port} HTTP/1.1\r\n".encode(
                "ascii"
            )
        )
        assert (
            f"Host: {destination.host}:{destination.port}\r\n".encode("ascii")
            in request
        )
    origin_server.close()
    await origin_server.wait_closed()


async def _reach_over_tcp(authority: TaskEgressAuthority, port: int) -> bytes:
    """One Task-local exchange through the entrypoint the Browser tool uses."""

    async with authority.open_tcp(_task_local(port)) as stream:
        await stream.send(b"GET /banner HTTP/1.1\r\nHost: localhost\r\n\r\n")
        return await stream.receive()


async def _reach_over_http(
    authority: TaskEgressAuthority,
    port: int,
) -> tuple[int, bytes]:
    """One Task-local exchange through the entrypoint the Web tool uses."""

    async with authority.open_http(
        NetworkHttpRequestHead(
            method="GET",
            url=f"http://localhost:{port}/banner",
        ),
        network_body(b"", block_bytes=1024),
    ) as exchange:
        body = b"".join([block async for block in exchange.body])
        return exchange.head.status_code, body


@pytest.mark.asyncio
@_seatbelt_required
async def test_a_host_side_tool_reaches_a_task_local_service(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The Web and Browser tools execute here, and `localhost` is the Task.

    The service is started through the real Shell session, and the authority is
    the very object those tools hold. The service retains its bound socket and
    reports its assigned port and what it served, so both exchanges reached
    the process the Task itself started rather than anything else on this
    machine's loopback.
    """

    authority = endpoint_authority()

    async with _task_shell_session(
        tmp_path / "workdir", egress=authority, process_registry=process_registry
    ) as shell:
        listening = tmp_path / "workdir" / "service.listening"
        serving = await shell.spawn_with_env(
            (
                sys.executable,
                "-c",
                _TASK_LOCAL_HTTP_SERVICE,
                "2",
                str(listening),
            ),
            60,
            env=None,
        )
        port = await _service_listening(listening, serving)

        first = await _reach_over_tcp(authority, port)
        status, body = await _reach_over_http(authority, port)
        served = await serving.completion

    assert _BANNER in first
    assert status == 200
    assert body == _BANNER
    assert "served=2" in served.stdout, served.stderr


@pytest.mark.asyncio
@_seatbelt_required
async def test_owned_task_local_traffic_is_unaffected_by_a_distinct_external_none(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """Enabled networking ignores legacy endpoint rules; disabling it is explicit."""

    permissionless = endpoint_authority()
    disabled = endpoint_authority(
        rules=(
            endpoint_rule(
                _EXTERNAL_ADDRESS[0],
                _EXTERNAL_ADDRESS[1],
                level=PermissionLevel.NONE,
            ),
        ),
    )
    external = NetworkDestinationRequirement(
        host=_EXTERNAL_ADDRESS[0],
        port=_EXTERNAL_ADDRESS[1],
    )

    async with _task_shell_session(
        tmp_path / "workdir", egress=disabled, process_registry=process_registry
    ) as shell:
        listening = tmp_path / "workdir" / "service.listening"
        serving = await shell.spawn_with_env(
            (
                sys.executable,
                "-c",
                _TASK_LOCAL_HTTP_SERVICE,
                "4",
                str(listening),
            ),
            60,
            env=None,
        )
        port = await _service_listening(listening, serving)

        permissionless_banner = await _reach_over_tcp(permissionless, port)
        permissionless_status, permissionless_body = await _reach_over_http(
            permissionless, port
        )
        disabled_banner = await _reach_over_tcp(disabled, port)
        disabled_status, disabled_body = await _reach_over_http(disabled, port)
        served = await serving.completion

    assert permissionless_banner.startswith(b"HTTP/1.1 200")
    assert _BANNER in permissionless_banner
    assert (permissionless_status, permissionless_body) == (200, _BANNER)
    assert _BANNER in disabled_banner
    assert (disabled_status, disabled_body) == (200, _BANNER)
    assert "served=4" in served.stdout, served.stderr

    # With networking disabled, on-request names the exact leaving, while
    # never refuses it. Legacy endpoint NONE is not a sandbox decision.
    asking = endpoint_authority(network=False)
    with pytest.raises(NetworkEgressDenied) as refused:
        async with asking.open_tcp(external):
            pass
    assert isinstance(refused.value.refusal, UnavailablePermissionRefusal)
    assert (
        refused.value.refusal.requirements[0].object
        == endpoint_rule(external.host, external.port).object
    )

    never = endpoint_authority(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(NetworkEgressDenied) as denied:
        async with never.open_tcp(external):
            pass
    assert isinstance(denied.value.refusal, DeniedPermissionRefusal)
    assert (
        denied.value.refusal.requirements[0].object
        == endpoint_rule(external.host, external.port).object
    )

    local_none = endpoint_authority(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(NetworkEgressDenied) as local_refusal:
        await _reach_over_tcp(local_none, port)
    assert isinstance(local_refusal.value.refusal, DeniedPermissionRefusal)


@pytest.mark.asyncio
@_seatbelt_required
async def test_the_host_loopback_is_reachable_from_a_task_on_this_platform(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The residual exposure this platform accepts, asserted rather than assumed.

    On an isolating platform the Host's own loopback service has no name inside
    a Task. Here the profile language has no subtraction, so admitting the
    Task's own environment admits every loopback service on the machine. The
    Host binds a service the Task never started and a Task command reaches it,
    which is why this boundary reports no isolated Task network guarantee —
    both halves of that difference are stated here, since the isolating
    platform's counterpart cannot run on this Host.
    """

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    host_port = int(listener.getsockname()[1])
    accepted: list[socket.socket] = []

    def _accept() -> None:
        """Serve exactly the one connection a reachable Host service would."""

        listener.settimeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        with suppress(OSError):
            connection, _address = listener.accept()
            connection.sendall(b"host-loopback-service")
            accepted.append(connection)

    thread = threading.Thread(target=_accept, daemon=True)
    thread.start()
    try:
        command = await _confined_command(
            tmp_path / "shell",
            kind=SandboxSubprocessKind.SHELL,
            base_cmd=(sys.executable, "-c", _HOST_LOOPBACK_CLIENT, str(host_port)),
            process_registry=process_registry,
            network=True,
        )
        process = await ManagedProcess.spawn(
            command,
            kind=ManagedProcessKind.PROBE,
            registry=process_registry,
            env=subprocess_environment(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output = await process.communicate(
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        finally:
            await process.finalize()
    finally:
        listener.close()
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    decoded = output.stdout.decode("utf-8", errors="replace")
    assert output.returncode == 0, output.stderr.decode("utf-8", errors="replace")
    assert decoded == "reached=host-loopback-service", (
        "this platform admits the whole loopback, so a Host service is reachable "
        f"from a Task; answer={decoded!r}"
    )
    assert len(accepted) == 1

    boundary = await ProcessBoundaryResolver(
        process_registry, scratch=process_scratch_for_tests()
    ).resolve()

    assert boundary.kind is ProcessBoundaryKind.SEATBELT
    assert not boundary.isolates_the_task_network, (
        "a platform whose Task shares the Host loopback must not report the "
        f"guarantee; guarantees={boundary.guarantees!r}"
    )


pytestmark = pytest.mark.contract_family("runtime.work")
