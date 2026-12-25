"""Resolve the host process boundary once during runtime startup."""

from __future__ import annotations

import asyncio
import hashlib
import os
import platform
import shutil
import stat
import sys
from enum import StrEnum
from pathlib import Path
from typing import TypedDict

from loguru import logger
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradation,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
)
from perdura.abi.execution.sandbox import (
    SandboxProcessHome,
    SandboxProfile,
    process_home_private_roots,
)
from perdura.abi.plugin.permission import NetworkEndpointPermissionObject
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessOutput,
    ProcessRegistry,
)
from perdura.infra.runtime.concurrent_preparation import ConcurrentPreparation
from perdura.infra.runtime.process_scratch import ProcessScratch
from perdura.infra.runtime.sandbox import task_namespace_entry
from perdura.infra.runtime.sandbox.isolation import (
    IsolationRequest,
    ProcessIsolationUnavailable,
    build_bwrap_cmd,
    select_isolation_backend,
)
from perdura.infra.runtime.sandbox.native_seccomp import native_seccomp_launch
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.network_gateway import (
    TaskNetworkGateway,
    TaskNetworkGatewayUnavailable,
)
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeLease,
    ProcessHomeRegistry,
    ProcessHomeUnavailable,
)
from perdura.infra.runtime.sandbox.process_launch import resolve_python_runtime_ro_paths
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    CONSTRUCTOR_PATH,
    NamespaceCredential,
)
from perdura.infra.runtime.sandbox.temp_root import (
    allocate_sandbox_socket_path,
)
from pydantic import BaseModel, ConfigDict
from transitions import Machine, MachineError

_MANAGED_GUARANTEES = (
    ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
    ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
    ProcessBoundaryGuarantee.RESOURCE_LIMITS,
    ProcessBoundaryGuarantee.HANDSHAKE_TIMEOUT,
)
_RELEASED_ISOLATION_GUARANTEES = (
    ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
    ProcessBoundaryGuarantee.RESOURCE_LIMITS,
    ProcessBoundaryGuarantee.HANDSHAKE_TIMEOUT,
)
_PREPARE_SYSTEM = "./scripts/install.sh --prepare-system"


def _host_namespace_inodes(*names: str) -> tuple[str, ...]:
    """The Host's own namespace identities, passed to the probe child as argv.

    The child proves each private namespace by showing its inode differs from
    these; a namespace is private because it is a different namespace, never
    because of which PID the child happens to hold inside it.
    """

    if sys.platform != "linux":
        return tuple("0" for _ in names)
    return tuple(str(os.stat(f"/proc/self/ns/{name}").st_ino) for name in names)


_PROBE_CHILD = """
import os
import pathlib
import socket
import sys

workdir = pathlib.Path(sys.argv[1])
readonly_file = pathlib.Path(sys.argv[2])
unix_path = sys.argv[3]
tcp_port = int(sys.argv[4])

if sys.platform == "linux":
    status = {}
    for line in pathlib.Path("/proc/self/status").read_text().splitlines():
        name, _, value = line.partition(":")
        status[name] = value.strip()
    if status.get("NoNewPrivs") != "1":
        raise RuntimeError("bwrap did not set no_new_privs")
    if status.get("Seccomp") != "2":
        raise RuntimeError("bwrap did not load the native seccomp program")
    # The ordinary credential holds nothing: every set, bounding included.
    for capability_set in ("CapEff", "CapPrm", "CapInh", "CapBnd", "CapAmb"):
        if capability_set not in status:
            raise RuntimeError(f"bwrap probe cannot observe {capability_set}")
        if int(status[capability_set], 16) != 0:
            raise RuntimeError(f"bwrap capability drop left {capability_set}")
    if os.stat("/proc/self/ns/pid").st_ino == int(sys.argv[7]):
        raise RuntimeError("bwrap did not create a private PID namespace")
    if os.stat("/proc/self/ns/user").st_ino == int(sys.argv[5]):
        raise RuntimeError("bwrap did not create a private user namespace")
    if os.stat("/proc/self/ns/ipc").st_ino == int(sys.argv[6]):
        raise RuntimeError("bwrap did not create a private IPC namespace")

if readonly_file.read_text(encoding="utf-8") != "probe-read-only":
    raise RuntimeError("read-only fixture content mismatch")
(workdir / "writable.txt").write_text("probe-write", encoding="utf-8")
try:
    readonly_file.write_text("forbidden", encoding="utf-8")
except OSError:
    pass
else:
    raise RuntimeError("read-only fixture accepted a write")

# A wait for an answer has no figure of its own: the Host bounds this whole
# child by the shared launch backstop and names the wait if it runs out.
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as unix_client:
    unix_client.connect(unix_path)

try:
    # product-budget: an isolated connect is refused at once; a reach is only
    # counted inside this window, which a refusal never waits for.
    with socket.create_connection(("127.0.0.1", tcp_port), timeout=2.0):
        tcp_connected = True
except OSError:
    tcp_connected = False
if tcp_connected:
    raise RuntimeError("external network isolation probe reached the host TCP socket")
"""

# Every claim the strict network boundary makes, checked from inside the Task
# namespace the gateway holds: the private resolver answers and only it does,
# a redirected connect keeps its original destination, a Task-local service is
# reached without the gateway seeing it, the Host's own loopback service is not
# reachable at all, and nothing else leaves.
_GATEWAY_PROBE_CHILD = """
import socket
import struct
import sys
import threading

probe_name = sys.argv[1]
host_loopback_port = int(sys.argv[2])

query = (
    b"\\x12\\x34\\x01\\x00\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00"
    + b"".join(
        bytes((len(label),)) + label.encode("ascii")
        for label in probe_name.split(".")
    )
    + b"\\x00\\x00\\x01\\x00\\x01"
)
# A wait for an answer has no figure of its own: the Host bounds this whole
# child by the shared launch backstop and names the wait if it runs out.
resolver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
resolver.sendto(query, ("127.0.0.1", 53))
answer, _peer = resolver.recvfrom(512)
resolver.close()
if len(answer) < 4:
    raise RuntimeError("private DNS stub returned no answer")
synthetic = socket.inet_ntoa(answer[-4:])

local = socket.socket()
local.bind(("127.0.0.1", 0))
local.listen(1)
local_port = local.getsockname()[1]

def _serve():
    connection, _address = local.accept()
    connection.sendall(b"task-local")
    connection.close()

threading.Thread(target=_serve, daemon=True).start()
with socket.create_connection(("127.0.0.1", local_port)) as loopback:
    if loopback.recv(16) != b"task-local":
        raise RuntimeError("a Task-local service was not reachable inside the namespace")

# The Host's own loopback service, named by the banner it and only it sends;
# the probe's authority holds no admission, so the forward is refused:
# the port could otherwise collide with the gateway's own listener.
try:
    # product-budget: a refused forward sends nothing; only a banner inside
    # this window would show the Host's service was reached.
    with socket.create_connection(("127.0.0.1", host_loopback_port), timeout=5.0) as h:
        host_banner = h.recv(32)
except OSError:
    host_banner = b""
if host_banner == b"host-loopback":
    raise RuntimeError("the Host's own loopback service was reachable from the Task")

for target in ((synthetic, 443), ("203.0.113.7", 993)):
    with socket.create_connection(target) as redirected:
        redirected.recv(16)

leaked = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# product-budget: a contained datagram gets no reply; silence for this window
# is the outcome under test, so it cannot wait for an answer.
leaked.settimeout(2.0)
try:
    leaked.sendto(b"probe", ("203.0.113.9", 53))
    leaked.recvfrom(64)
except OSError:
    pass
else:
    raise RuntimeError("external UDP left the Task network namespace")
finally:
    leaked.close()
"""
_GATEWAY_PROBE_NAME = "probe.invalid"
_GATEWAY_PROBE_OPERATION = "sandbox-network-gateway-probe"
_GATEWAY_PROBE_LITERAL = "203.0.113.7|993"


class ProcessBoundaryResolutionState(StrEnum):
    NEW = "new"
    PROBING_OS = "probing_os"
    RESOLVED_OS = "resolved_os"
    RESOLVED_MANAGED = "resolved_managed"
    FAILED = "failed"


class _TransitionDef(TypedDict):
    source: ProcessBoundaryResolutionState
    dest: ProcessBoundaryResolutionState


def _seatbelt_boundary(sandbox_exec_path: str) -> ResolvedProcessBoundary:
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.SEATBELT,
        executable=Path(sandbox_exec_path),
        guarantees=(
            *_MANAGED_GUARANTEES,
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
            ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
            ProcessBoundaryGuarantee.NETWORK_ISOLATION,
        ),
    )


class SandboxCapabilityProbeResult(BaseModel):
    """Bounded result of the one complete OS-sandbox capability probe."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    returncode: int
    stderr: str
    command_summary: tuple[str, ...] = ()
    rendered_profile: str | None = None


async def probe_os_sandbox_capabilities(
    kind: ProcessBoundaryKind,
    executable: str,
    *,
    process_registry: ProcessRegistry,
    scratch: ProcessScratch,
) -> SandboxCapabilityProbeResult:
    """Prove the complete configured OS-sandbox contract through its renderer.

    The probe waits for its child's result or exit. A loaded machine only makes
    that slower, so the launch backstop alone bounds it, for a child that hangs.
    """
    if kind not in {ProcessBoundaryKind.BWRAP, ProcessBoundaryKind.SEATBELT}:
        raise ValueError(
            "location=probe_os_sandbox_capabilities; "
            f"reason=unsupported probe backend {kind.value!r}; "
            f"context={{'executable': {executable!r}}}"
        )
    process: ManagedProcess | None = None
    awaited = "probe fixture"
    unix_server: asyncio.AbstractServer | None = None
    tcp_server: asyncio.AbstractServer | None = None
    unix_path = allocate_sandbox_socket_path("perdura-probe")
    try:
        async with asyncio.timeout(LAUNCH_BACKSTOP_SECONDS):
            with scratch.temporary_directory("sandbox-probe-") as probe_root_value:
                # The probe child receives these paths as argv and must be able
                # to use them under its own profile, so they are resolved here
                # rather than only where the profile is rendered.
                probe_root = Path(probe_root_value).resolve()
                workdir = probe_root / "workdir"
                readonly_dir = probe_root / "readonly"
                workdir.mkdir()
                readonly_dir.mkdir()
                readonly_file = readonly_dir / "fixture.txt"
                readonly_file.write_text("probe-read-only", encoding="utf-8")

                unix_server = await asyncio.start_unix_server(
                    _close_probe_connection,
                    path=unix_path,
                )
                tcp_server = await asyncio.start_server(
                    _close_probe_connection,
                    host="127.0.0.1",
                    port=0,
                )
                tcp_sockets = tcp_server.sockets
                if tcp_sockets is None or len(tcp_sockets) != 1:
                    raise RuntimeError(
                        "location=probe_os_sandbox_capabilities; "
                        "reason=TCP probe endpoint did not expose exactly one socket; "
                        f"context={{'backend': {kind.value!r}}}"
                    )
                tcp_port = int(tcp_sockets[0].getsockname()[1])
                runtime_paths = await resolve_python_runtime_ro_paths(
                    Path(sys.executable),
                    process_registry=process_registry,
                )
                command = _probe_command(
                    kind,
                    executable,
                    workdir=workdir,
                    readonly_file=readonly_file,
                    unix_path=unix_path,
                    tcp_port=tcp_port,
                    runtime_paths=runtime_paths,
                )
                # The child runs where a Task child runs, in its granted
                # workdir: an inherited Host working directory is on a `-c`
                # interpreter's import path and need not be readable under
                # the profile, which would fail the probe by launch location.
                with native_seccomp_launch(command) as (
                    launch_argv,
                    seccomp_descriptors,
                ):
                    process = await ManagedProcess.spawn(
                        launch_argv,
                        kind=ManagedProcessKind.PROBE,
                        registry=process_registry,
                        cwd=str(workdir),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        pass_fds=seccomp_descriptors,
                    )
                awaited = f"probe child result pid={process.pid}"
                output = await process.communicate()
                stderr = output.stderr.decode("utf-8", errors="replace").strip()
                command_summary = _probe_command_summary(command)
                rendered_profile = (
                    command[2][:4096]
                    if kind is ProcessBoundaryKind.SEATBELT and len(command) > 2
                    else None
                )
                return SandboxCapabilityProbeResult(
                    returncode=int(
                        output.returncode if output.returncode is not None else -1
                    ),
                    stderr=stderr[:4096],
                    command_summary=command_summary,
                    rendered_profile=rendered_profile,
                )
    except TimeoutError as exc:
        raise TimeoutError(
            f"{kind.value} complete capability probe did not answer within the "
            f"launch backstop; awaited={awaited!r} "
            f"backstop_seconds={LAUNCH_BACKSTOP_SECONDS!r}"
        ) from exc
    finally:
        if process is not None:
            await process.terminate(grace_s=1.0)
            await process.finalize()
        for server in (unix_server, tcp_server):
            if server is None:
                continue
            server.close()
            await server.wait_closed()
        unix_path.unlink(missing_ok=True)


def _probe_command(
    kind: ProcessBoundaryKind,
    executable: str,
    *,
    workdir: Path,
    readonly_file: Path,
    unix_path: Path,
    tcp_port: int,
    runtime_paths: tuple[Path, ...],
) -> tuple[str, ...]:
    """Render the complete probe child command through the production renderer."""

    request = IsolationRequest(
        base_cmd=(
            sys.executable,
            "-c",
            _PROBE_CHILD,
            str(workdir),
            str(readonly_file),
            str(unix_path),
            str(tcp_port),
            *_host_namespace_inodes("user", "ipc", "pid"),
        ),
        workdir=workdir,
        runtime_identity="sandbox-capability-probe",
        extra_ro_paths=tuple(str(path) for path in runtime_paths),
        ipc_socket_paths=(str(unix_path),),
        sandbox_profile=SandboxProfile(
            profile_id="sandbox-capability-probe",
            file_read_roots=(str(readonly_file.parent),),
            file_write_roots=(str(workdir),),
        ),
        credential=NamespaceCredential.ORDINARY,
        native_hardening=kind is ProcessBoundaryKind.BWRAP,
    )
    return select_isolation_backend(_probe_boundary(kind, executable)).isolate(request)


# A complete Seatbelt probe that succeeded, kept for the life of the process
# under the identity of everything that decides its outcome. A failed
# probe is never kept, and bwrap is never kept.
_SEATBELT_PROBES = ConcurrentPreparation[
    tuple[str, ...], SandboxCapabilityProbeResult
]()
_PROBE_PLACEHOLDER_ROOT = Path("/perdura-probe")


def _file_identity(path: str) -> tuple[str, ...]:
    real = os.path.realpath(path)
    status = os.stat(real)
    return (
        real,
        str(status.st_dev),
        str(status.st_ino),
        str(status.st_size),
        str(status.st_mtime_ns),
        str(status.st_ctime_ns),
    )


def _seatbelt_probe_key(sandbox_exec: str) -> tuple[str, ...] | None:
    """Everything a complete Seatbelt probe's outcome depends on.

    The probe's per-call fixture paths and port are placeholders here, so two
    probes of the same executable, interpreter, kernel and renderer share a key.
    The interpreter's runtime read roots are a function of the interpreter,
    which the key already names. None when an executable cannot be identified.
    """

    command = _probe_command(
        ProcessBoundaryKind.SEATBELT,
        sandbox_exec,
        workdir=_PROBE_PLACEHOLDER_ROOT / "workdir",
        readonly_file=_PROBE_PLACEHOLDER_ROOT / "readonly" / "fixture.txt",
        unix_path=_PROBE_PLACEHOLDER_ROOT / "probe.sock",
        tcp_port=0,
        runtime_paths=(),
    )
    profile = command[2] if len(command) > 2 else ""
    kernel = os.uname()
    try:
        executables = (*_file_identity(sandbox_exec), *_file_identity(sys.executable))
    except OSError:
        # An executable that cannot be identified cannot have been proven;
        # the probe runs and reports it.
        return None
    return (
        *executables,
        kernel.release,
        kernel.version,
        hashlib.sha256(profile.encode("utf-8")).hexdigest(),
    )


async def _close_probe_connection(
    _reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    writer.close()
    await writer.wait_closed()


async def probe_copy_on_write_home(
    *, process_registry: ProcessRegistry, scratch: ProcessScratch
) -> bool:
    """Prove this Host can present a Task's private home the way a Task gets it.

    The probe composes the view production composes: a read-only Host lower and
    a Context-private upper inside that home, presented at its original path.
    It proves that ordinary files read through the view, existing files copy
    up without changing their Host source, private state remains masked, a
    credential file stays closed and one the Host lacks is absent,
    and that writes of both namespace credentials land in the private upper
    alone. A platform that cannot is not offered the Host-CLI profile at all;
    only a configuration that explicitly demands it gets a refusal.
    """

    if sys.platform != "linux":
        return False
    registry = ProcessHomeRegistry(process_registry)
    with scratch.temporary_directory("process-home-probe-") as root_value:
        root = Path(root_value).resolve()
        host_home = root / "home"
        host_home.mkdir()
        granted = host_home / "granted.txt"
        granted.write_text("granted", encoding="utf-8")
        ordinary_source = host_home / "ordinary-source.txt"
        ordinary_source.write_text("ordinary-source", encoding="utf-8")
        closed, missing = host_home / "closed-file", host_home / "missing-file"
        closed.write_text("closed", encoding="utf-8")
        private = host_home / ".context-private"
        process_home = SandboxProcessHome(
            host_home=str(host_home),
            lower=str(host_home),
            upper=str(private / "upper"),
            work=str(private / "work"),
            merged=str(root / "merged"),
        )
        profile = SandboxProfile(
            profile_id="process-home-probe",
            file_read_roots=("/",),
            file_scoped_roots=(str(private),),
            file_excluded_roots=(
                str(closed),
                str(missing),
                *process_home_private_roots(process_home),
            ),
            file_excluded_files=(str(closed), str(missing)),
            process_home=process_home,
        )
        awaited = "home setup"
        try:
            async with asyncio.timeout(LAUNCH_BACKSTOP_SECONDS):
                lease = await registry.acquire(
                    runtime_identity="sandbox-process-home-probe",
                    process_home=process_home,
                    profile=profile,
                )
                awaited = "ordinary read and write probe"
                ordinary = await _probe_process_home_command(
                    lease,
                    (
                        "/bin/sh",
                        "-c",
                        'test "$(cat "$1/granted.txt")" = granted && '
                        'test "$(cat "$1/ordinary-source.txt")" = ordinary-source && '
                        'printf copy-up >"$1/ordinary-source.txt" && '
                        'test ! -e "$1/.context-private/upper" && '
                        '! cat "$1/closed-file" && test ! -e "$1/missing-file" && '
                        'printf ordinary >"$1/ordinary.txt"',
                        "process-home-probe",
                        process_home.host_home,
                    ),
                    profile=profile,
                    credential=NamespaceCredential.ORDINARY,
                    workdir=host_home,
                    process_registry=process_registry,
                )
                awaited = "elevated write probe"
                elevated = await _probe_process_home_command(
                    lease,
                    (
                        "/bin/sh",
                        "-c",
                        'printf elevated >"$1/elevated.txt"',
                        "process-home-probe",
                        process_home.host_home,
                    ),
                    profile=profile,
                    credential=NamespaceCredential.ELEVATED,
                    workdir=host_home,
                    process_registry=process_registry,
                )
                if ordinary.returncode != 0 or elevated.returncode != 0:
                    raise ProcessHomeUnavailable(
                        "process_boundary_resolver.py:probe_copy_on_write_home: "
                        "ordinary read, scoped state or private write probe "
                        f"failed; ordinary={ordinary!r} elevated={elevated!r}"
                    )
                upper = Path(process_home.upper)
                escaped = sorted(
                    entry.name
                    for directory in (host_home, Path(process_home.lower))
                    for entry in directory.iterdir()
                    if entry.name in {"ordinary.txt", "elevated.txt"}
                )
                if escaped or not (
                    (upper / "ordinary.txt").is_file()
                    and (upper / "elevated.txt").is_file()
                    and (upper / "ordinary-source.txt").read_text() == "copy-up"
                    and ordinary_source.read_text() == "ordinary-source"
                ):
                    raise ProcessHomeUnavailable(
                        "process_boundary_resolver.py:probe_copy_on_write_home: "
                        "Task-private writes did not stay in the private upper; "
                        f"escaped={escaped!r}"
                    )
        except (ProcessHomeUnavailable, OSError, TimeoutError) as error:
            logger.info(
                "[process-boundary] copy-on-write Host home unavailable: {} "
                "awaited={} backstop_seconds={}",
                f"{type(error).__name__}: {error}",
                awaited,
                LAUNCH_BACKSTOP_SECONDS,
            )
            return False
        await lease.release()
        return True


async def _probe_process_home_command(
    lease: ProcessHomeLease,
    argv: tuple[str, ...],
    *,
    profile: SandboxProfile,
    credential: NamespaceCredential,
    workdir: Path,
    process_registry: ProcessRegistry,
) -> ProcessOutput:
    command = build_bwrap_cmd(
        list(argv),
        workdir,
        sandbox_profile=profile,
        credential=credential,
    )
    process = await ManagedProcess.spawn(
        lease.wrap(command, credential=NamespaceCredential.ELEVATED),
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        pass_fds=lease.pass_fds,
    )
    try:
        return await process.communicate()
    finally:
        await process.terminate(grace_s=1.0)
        await process.finalize()


async def _serve_host_loopback_banner(
    _reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    writer.write(b"host-loopback")
    await writer.drain()
    writer.close()
    await writer.wait_closed()


async def probe_task_network_gateway(
    *, process_registry: ProcessRegistry, scratch: ProcessScratch
) -> bool:
    """Prove the whole strict network boundary on this Host, then remove it.

    One child inside the namespace exercises every claim at once: the private
    resolver answers, a redirected connect keeps the name or literal it was
    aimed at, a Task-local service is reached through the gateway's own
    namespace, the Host's own loopback service is reached only through the Host
    authority's admission, and no other egress leaves. The probe's authority
    holds no admission, so the Host banner stays unreachable, which is the proof
    that the forward is mediated and not a route the namespace owns. The ledger
    is the proof for what left, because a destination can only appear in it by
    travelling the redirect, the Unix bridge and the authority.
    """

    if sys.platform != "linux":
        return False
    authority = TaskEgressAuthority()
    gateway = TaskNetworkGateway(
        runtime_identity=_GATEWAY_PROBE_OPERATION,
        egress=authority,
        host_loopback=authority.for_host_loopback(),
        task_network=authority.task_network,
        process_registry=process_registry,
        scratch=scratch,
    )
    host_loopback: asyncio.AbstractServer | None = None
    child: ManagedProcess | None = None
    output: ProcessOutput | None = None
    failure: Exception | None = None
    awaited = "gateway start"
    try:
        async with asyncio.timeout(LAUNCH_BACKSTOP_SECONDS):
            host_loopback = await asyncio.start_server(
                _serve_host_loopback_banner,
                host="127.0.0.1",
                port=0,
            )
            sockets = host_loopback.sockets
            if sockets is None or len(sockets) != 1:
                raise OSError(
                    "process_boundary_resolver.py:probe_task_network_gateway: the "
                    "Host loopback probe endpoint did not expose exactly one "
                    f"socket; sockets={sockets!r}"
                )
            host_loopback_port = int(sockets[0].getsockname()[1])
            await gateway.start()
            gateway.ledger.open_invocation(_GATEWAY_PROBE_OPERATION)
            child = await ManagedProcess.spawn(
                gateway.wrap(
                    (
                        sys.executable,
                        "-c",
                        _GATEWAY_PROBE_CHILD,
                        _GATEWAY_PROBE_NAME,
                        str(host_loopback_port),
                    ),
                    credential=NamespaceCredential.ELEVATED,
                ),
                kind=ManagedProcessKind.PROBE,
                registry=process_registry,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=gateway.pass_fds,
            )
            awaited = f"gateway probe child result pid={child.pid}"
            output = await child.communicate()
    except (TaskNetworkGatewayUnavailable, OSError, TimeoutError) as error:
        failure = error
    finally:
        if child is not None:
            await child.terminate(grace_s=1.0)
            await child.finalize()
        await gateway.aclose()
        await _close_probe_server(host_loopback)
    if failure is not None:
        logger.info(
            "[process-boundary] transparent Task gateway unavailable: {} "
            "awaited={} backstop_seconds={}",
            f"{type(failure).__name__}: {failure}",
            awaited,
            LAUNCH_BACKSTOP_SECONDS,
        )
        return False
    if output is None:
        raise RuntimeError(
            "process_boundary_resolver.py:probe_task_network_gateway: "
            "gateway probe completed without a process result"
        )
    refused = {
        f"{requirement.object.host}|{requirement.object.port}"
        for refusal in gateway.ledger.close_invocation(_GATEWAY_PROBE_OPERATION)
        for requirement in refusal.requirements
        if isinstance(requirement.object, NetworkEndpointPermissionObject)
    }
    if output.returncode != 0:
        logger.info(
            "[process-boundary] transparent Task gateway probe failed "
            "returncode={} stderr={}",
            output.returncode,
            output.stderr.decode("utf-8", errors="replace").strip()[:1024],
        )
        return False
    expected = {f"{_GATEWAY_PROBE_NAME}|443", _GATEWAY_PROBE_LITERAL, "203.0.113.9|53"}
    if expected.issubset(refused):
        return not gateway.resolver_file.exists()
    logger.info(
        "[process-boundary] transparent Task gateway did not carry every probed "
        "destination; expected={} observed={}",
        sorted(expected),
        sorted(refused),
    )
    return False


async def _close_probe_server(server: asyncio.AbstractServer | None) -> None:
    if server is None:
        return
    server.close()
    await server.wait_closed()


def _probe_command_summary(command: tuple[str, ...]) -> tuple[str, ...]:
    if not command:
        return ()
    if len(command) >= 3 and command[1] == "-p":
        base_executable = command[3] if len(command) > 3 else "<missing>"
        return (command[0], command[1], "<inline-profile>", base_executable)
    base_executable = command[-1] if command else "<missing>"
    return (command[0], "<rendered-arguments>", base_executable)


def _probe_boundary(
    kind: ProcessBoundaryKind,
    executable: str,
) -> ResolvedProcessBoundary:
    guarantees = (
        *_MANAGED_GUARANTEES,
        ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
        ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
    )
    if kind is ProcessBoundaryKind.BWRAP:
        guarantees = (
            *guarantees,
            ProcessBoundaryGuarantee.PRIVATE_TMP,
            ProcessBoundaryGuarantee.USER_NAMESPACE,
            ProcessBoundaryGuarantee.PID_NAMESPACE,
            ProcessBoundaryGuarantee.IPC_NAMESPACE,
            ProcessBoundaryGuarantee.NO_NEW_PRIVILEGES,
            ProcessBoundaryGuarantee.CAPABILITY_DROP,
            ProcessBoundaryGuarantee.NATIVE_SECCOMP,
        )
    guarantees = (*guarantees, ProcessBoundaryGuarantee.NETWORK_ISOLATION)
    return ResolvedProcessBoundary(
        kind=kind,
        executable=Path(executable),
        guarantees=guarantees,
    )


def prepared_constructor_problem() -> tuple[ProcessBoundaryDegradationCode, str] | None:
    """Prove the immutable installed construction authority before running it."""
    installed = Path(CONSTRUCTOR_PATH)
    try:
        metadata = installed.lstat()
        source = Path(task_namespace_entry.__file__).read_bytes()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_mode & 0o022
            or not metadata.st_mode & stat.S_IXUSR
            or hashlib.sha256(installed.read_bytes()).digest()
            != hashlib.sha256(source).digest()
        ):
            return (
                ProcessBoundaryDegradationCode.CONSTRUCTOR_NOT_PREPARED,
                "installed namespace constructor is not the root-owned checkout source",
            )
        for parent in installed.parents:
            parent_metadata = parent.stat()
            if parent_metadata.st_uid != 0 or parent_metadata.st_mode & 0o022:
                return (
                    ProcessBoundaryDegradationCode.CONSTRUCTOR_NOT_PREPARED,
                    "installed namespace constructor has writable ancestry",
                )
    except OSError as error:
        return (
            ProcessBoundaryDegradationCode.CONSTRUCTOR_NOT_PREPARED,
            f"namespace constructor is not prepared: {error}",
        )
    restriction = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    if restriction.exists() and restriction.read_text().strip() == "1":
        # Loaded-policy state is privileged. The installer verifies it as root;
        # the ordinary complete construction probe verifies actual enforcement.
        profile = Path("/etc/apparmor.d/perdura-task-namespace-entry")
        expected = (
            Path(task_namespace_entry.__file__).resolve().parents[7]
            / "scripts/perdura-task-namespace-entry.apparmor"
        )
        try:
            if profile.read_bytes() != expected.read_bytes():
                return (
                    ProcessBoundaryDegradationCode.USERNS_RESTRICTED_WITHOUT_PROFILE,
                    "the restricted user namespace constructor profile is not prepared",
                )
        except OSError as error:
            return (
                ProcessBoundaryDegradationCode.USERNS_RESTRICTED_WITHOUT_PROFILE,
                f"the restricted user namespace constructor profile is unavailable: {error}",
            )
    return None


class ProcessBoundaryResolver:
    """Own the single startup resolution and expose it to all launchers."""

    _TRANSITIONS: tuple[_TransitionDef, ...] = (
        {
            "source": ProcessBoundaryResolutionState.NEW,
            "dest": ProcessBoundaryResolutionState.PROBING_OS,
        },
        {
            "source": ProcessBoundaryResolutionState.PROBING_OS,
            "dest": ProcessBoundaryResolutionState.RESOLVED_OS,
        },
        {
            "source": ProcessBoundaryResolutionState.PROBING_OS,
            "dest": ProcessBoundaryResolutionState.RESOLVED_MANAGED,
        },
        {
            "source": ProcessBoundaryResolutionState.PROBING_OS,
            "dest": ProcessBoundaryResolutionState.FAILED,
        },
    )

    def __init__(
        self,
        process_registry: ProcessRegistry,
        *,
        scratch: ProcessScratch,
    ) -> None:
        self._process_registry = process_registry
        self._scratch = scratch
        self._resolve_lock = asyncio.Lock()
        self._resolved: ResolvedProcessBoundary | None = None
        self._state_name = ProcessBoundaryResolutionState.NEW.value
        self._machine = Machine(
            model=self,
            states=[state.value for state in ProcessBoundaryResolutionState],
            initial=ProcessBoundaryResolutionState.NEW.value,
            ignore_invalid_triggers=False,
            auto_transitions=False,
            model_attribute="_state_name",
        )
        for transition in self._TRANSITIONS:
            self._machine.add_transition(
                "_go",
                transition["source"].value,
                transition["dest"].value,
            )

    @property
    def state(self) -> ProcessBoundaryResolutionState:
        return ProcessBoundaryResolutionState(self._state_name)

    def _valid_dests(
        self, source: ProcessBoundaryResolutionState
    ) -> frozenset[ProcessBoundaryResolutionState]:
        return frozenset(
            ProcessBoundaryResolutionState(transition.dest)
            for transition in self._machine.get_transitions(source=source.value)
        )

    def _transition_to(self, dest: ProcessBoundaryResolutionState) -> None:
        current = self.state
        if current is dest:
            return
        if dest not in self._valid_dests(current):
            raise MachineError(
                "[process-boundary] invalid transition "
                f"{current.value!r} -> {dest.value!r}"
            )
        self._machine.set_state(dest.value)

    @property
    def resolved(self) -> ResolvedProcessBoundary | None:
        return self._resolved

    async def resolve(self) -> ResolvedProcessBoundary:
        if self._resolved is not None:
            return self._resolved
        async with self._resolve_lock:
            if self._resolved is not None:
                return self._resolved
            self._transition_to(ProcessBoundaryResolutionState.PROBING_OS)
            try:
                system = platform.system()
                if system == "Linux":
                    boundary = await self._resolve_linux()
                elif system == "Darwin":
                    boundary = await self._resolve_darwin()
                else:
                    boundary = self._managed(
                        ProcessBoundaryDegradationCode.UNSUPPORTED_PLATFORM,
                        f"host platform system={system!r} has no validated OS boundary",
                    )
            except Exception:
                self._transition_to(ProcessBoundaryResolutionState.FAILED)
                raise
            self._transition_to(
                ProcessBoundaryResolutionState.RESOLVED_OS
                if boundary.degradation is None
                else ProcessBoundaryResolutionState.RESOLVED_MANAGED
            )
            self._resolved = boundary
            if boundary.degradation is None:
                logger.info(
                    "[process-boundary] scope=host_capability resolved {}",
                    boundary.describe(),
                )
            else:
                logger.warning(
                    "[process-boundary] scope=host_capability resolved {} detail={}",
                    boundary.describe(),
                    boundary.degradation.detail,
                )
            # An inactive sandbox is a warning; an active one is already stated by
            # the process-boundary line above. The Host starts either way.
            if boundary.isolation_released:
                logger.warning(
                    "[sandbox] mode=inactive backend={} -- full-access runs with no OS sandbox",
                    boundary.kind.value,
                )
            elif boundary.degradation is not None:
                logger.warning(
                    "[sandbox] mode=inactive backend={} reason={}: {} -- "
                    "No system sandbox. Perdura's own write-scope checks remain",
                    boundary.kind.value,
                    boundary.degradation.code.value,
                    boundary.degradation.detail,
                )
            else:
                logger.debug("[sandbox] mode=active backend={}", boundary.kind.value)
            record_task_network_environment(boundary)
            return boundary

    async def _resolve_linux(self) -> ResolvedProcessBoundary:
        bwrap_path = shutil.which("bwrap")
        if bwrap_path is None:
            return self._linux_unavailable(
                ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND,
                "bwrap is not available on PATH",
            )
        problem = prepared_constructor_problem()
        if problem is not None:
            return self._linux_unavailable(*problem)
        try:
            probe = await probe_os_sandbox_capabilities(
                ProcessBoundaryKind.BWRAP,
                bwrap_path,
                process_registry=self._process_registry,
                scratch=self._scratch,
            )
        except TimeoutError as exc:
            return self._linux_unavailable(
                ProcessBoundaryDegradationCode.PROBE_TIMEOUT,
                f"bwrap capability probe: {exc}",
            )
        except OSError as exc:
            return self._linux_unavailable(
                ProcessBoundaryDegradationCode.EXECUTION_DENIED,
                f"bwrap capability probe could not execute: {exc}",
            )
        if probe.returncode != 0:
            return self._linux_unavailable(
                ProcessBoundaryDegradationCode.PROBE_FAILED,
                "bwrap complete profile probe failed "
                f"returncode={probe.returncode} stderr={probe.stderr!r} "
                f"command={probe.command_summary!r}",
            )
        if not await probe_copy_on_write_home(
            process_registry=self._process_registry,
            scratch=self._scratch,
        ):
            return self._linux_unavailable(
                ProcessBoundaryDegradationCode.HOME_PROBE_FAILED,
                "The copy-on-write Host home probe failed",
            )
        if not await probe_task_network_gateway(
            process_registry=self._process_registry,
            scratch=self._scratch,
        ):
            return self._linux_unavailable(
                ProcessBoundaryDegradationCode.GATEWAY_PROBE_FAILED,
                "The Task network gateway probe failed",
            )
        return ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.BWRAP,
            executable=Path(bwrap_path),
            guarantees=(
                *_MANAGED_GUARANTEES,
                ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
                ProcessBoundaryGuarantee.PRIVATE_TMP,
                ProcessBoundaryGuarantee.USER_NAMESPACE,
                ProcessBoundaryGuarantee.PID_NAMESPACE,
                ProcessBoundaryGuarantee.IPC_NAMESPACE,
                ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
                ProcessBoundaryGuarantee.NO_NEW_PRIVILEGES,
                ProcessBoundaryGuarantee.CAPABILITY_DROP,
                ProcessBoundaryGuarantee.NATIVE_SECCOMP,
                ProcessBoundaryGuarantee.NETWORK_ISOLATION,
                ProcessBoundaryGuarantee.COPY_ON_WRITE_HOME,
                ProcessBoundaryGuarantee.TRANSPARENT_NETWORK_GATEWAY,
                ProcessBoundaryGuarantee.ISOLATED_TASK_NETWORK,
            ),
        )

    @staticmethod
    def _linux_unavailable(
        code: ProcessBoundaryDegradationCode, detail: str
    ) -> ResolvedProcessBoundary:
        return ProcessBoundaryResolver._managed(code, detail)

    async def _resolve_darwin(self) -> ResolvedProcessBoundary:
        sandbox_exec_path = shutil.which("sandbox-exec")
        if sandbox_exec_path is None:
            return self._managed(
                ProcessBoundaryDegradationCode.SEATBELT_NOT_FOUND,
                "sandbox-exec is not available on PATH; using managed subprocess lifecycle",
            )
        probe_key = _seatbelt_probe_key(sandbox_exec_path)

        async def run_probe() -> SandboxCapabilityProbeResult:
            return await probe_os_sandbox_capabilities(
                ProcessBoundaryKind.SEATBELT,
                sandbox_exec_path,
                process_registry=self._process_registry,
                scratch=self._scratch,
            )

        try:
            probe = (
                await run_probe()
                if probe_key is None
                else await _SEATBELT_PROBES.resolve(
                    probe_key, run_probe, retain=lambda result: result.returncode == 0
                )
            )
        except (OSError, TimeoutError) as exc:
            return self._managed(
                ProcessBoundaryDegradationCode.SEATBELT_PROBE_FAILED,
                "Seatbelt capability probe could not complete "
                f"error={type(exc).__name__}: {exc}",
            )
        if probe.returncode != 0:
            return self._managed(
                ProcessBoundaryDegradationCode.SEATBELT_PROBE_FAILED,
                "Seatbelt complete profile probe failed "
                f"returncode={probe.returncode} stderr={probe.stderr!r} "
                f"command={probe.command_summary!r} "
                f"profile={probe.rendered_profile!r}",
            )
        return _seatbelt_boundary(sandbox_exec_path)

    @staticmethod
    def _managed(
        code: ProcessBoundaryDegradationCode,
        detail: str,
    ) -> ResolvedProcessBoundary:
        return ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            guarantees=_MANAGED_GUARANTEES,
            degradation=ProcessBoundaryDegradation(
                code=code,
                detail=(
                    f"{detail} No system sandbox. Perdura's own write-scope checks "
                    f"remain. Prepare the host with {_PREPARE_SYSTEM}."
                ),
            ),
        )


def resolve_boundary_for_mode(
    capability: ResolvedProcessBoundary | None,
    mode: SandboxMode,
) -> ResolvedProcessBoundary:
    """Select one Task boundary from the Host capability when the mode needs it.

    ``full-access`` releases the OS sandbox and does not consult the Host
    capability. ``read-only`` and ``workspace-write`` use the capability the
    Host already probed. When that probe found no usable OS sandbox, the
    capability is a managed process: the run continues, and Perdura's own
    write-scope checks remain. A confined mode with no capability probe is
    an error.
    """

    if mode.releases_isolation:
        return ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            mode=mode,
            isolation_released=True,
            guarantees=_RELEASED_ISOLATION_GUARANTEES,
            degradation=ProcessBoundaryDegradation(
                code=ProcessBoundaryDegradationCode.UNSANDBOXED,
                detail="full-access runs with no OS sandbox",
            ),
        )
    if capability is None:
        raise ValueError("A confined sandbox mode requires the Host capability probe")
    return capability.model_copy(update={"mode": mode})


def record_task_network_environment(boundary: ResolvedProcessBoundary) -> None:
    """Record at startup what this platform decided about the Task's network.

    Where the platform does not isolate the Task network, the line states the
    reachability as information, never as isolation: a Task reaches the services
    on this computer's loopback, which an Agent needs in order to use the local
    services its person runs.
    """

    if boundary.isolates_the_task_network:
        logger.info(
            "[process-boundary] scope=host_capability isolated_task_network=true backend={} "
            "realization='the Task holds its own network namespace; the Host "
            "loopback has no name inside a Task'",
            boundary.kind.value,
        )
        return
    realization = (
        "full-access runs with no OS sandbox; " if boundary.isolation_released else ""
    )
    logger.info(
        "[process-boundary] {}backend={} Tasks can reach services on this "
        "computer's loopback (localhost), including this Host.",
        realization,
        boundary.kind.value,
    )


def resolve_host_execution_policy(
    policy: HostExecutionPolicy,
    boundary: ResolvedProcessBoundary,
) -> HostExecutionPolicy:
    """Bind the declared Host execution policy to what this platform proved.

    ``PLATFORM_MAXIMUM`` asks for the strongest profile the resolved boundary
    can prove, so it becomes ``READ_ONLY`` where the copy-on-write Host home is
    provable and ``RUNTIME_MINIMAL`` where it is not, and the decision is
    recorded at startup. An explicit ``READ_ONLY`` is a demand rather than a
    request: a platform that cannot satisfy it refuses instead of degrading,
    because degrading would silently run every CLI against a Host home it was
    promised it would see.
    """

    provable = ProcessBoundaryGuarantee.COPY_ON_WRITE_HOME in boundary.guarantees
    if policy.host_filesystem is HostFilesystemMode.READ_ONLY and not provable:
        raise ProcessIsolationUnavailable(
            "[sandbox] process_boundary_resolver.py:resolve_host_execution_policy: "
            "security.host_execution.host_filesystem=read_only needs a "
            "copy-on-write Host home this process boundary cannot prove; "
            f"backend={boundary.kind.value!r} "
            f"guarantees={tuple(item.value for item in boundary.guarantees)!r}; "
            "set it to runtime_minimal or platform_maximum to run without a "
            "Host-CLI profile"
        )
    if policy.host_filesystem is not HostFilesystemMode.PLATFORM_MAXIMUM:
        return policy
    resolved = (
        HostFilesystemMode.READ_ONLY if provable else HostFilesystemMode.RUNTIME_MINIMAL
    )
    logger.debug(
        "[process-boundary] host_filesystem=platform_maximum resolved to {} "
        "backend={} copy_on_write_home={}",
        resolved.value,
        boundary.kind.value,
        provable,
    )
    return policy.model_copy(update={"host_filesystem": resolved})


__all__ = [
    "ProcessBoundaryResolutionState",
    "ProcessBoundaryResolver",
    "SandboxCapabilityProbeResult",
    "probe_copy_on_write_home",
    "probe_os_sandbox_capabilities",
    "probe_task_network_gateway",
    "record_task_network_environment",
    "resolve_host_execution_policy",
]
