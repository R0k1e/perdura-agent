"""Behavior: every byte a Task's commands send leaves through one authority.

These run real commands in a real bubblewrap Shell session, inside the real
private network namespace its gateway holds, against real TCP and TLS origins
on this Host. The client is deliberately proxy-oblivious: it opens a raw socket
and never reads a proxy environment variable, because that is the shape of the
IMAP, SMTP and database clients an Agent will actually run, and it is the shape
that a proxy environment convention cannot mediate.

What is proven here cannot be proven with a double: that an unauthorized
endpoint receives no connection at all, that the permission the result asks for
names the endpoint the command aimed at, that the Task's own loopback stays its
own, that TLS is the origin's own certificate end to end, and that nothing
survives the session that produced it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import shutil
import socket
import ssl
import struct
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from helpers.instance_cache import instance_cache_for_tests
from helpers.native_shell_launch import native_shell_launch
from helpers.network_object_admission import endpoint_authority
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import create_tls_material
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkHttpRequestHead,
    network_body,
)
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import (
    OUTBOUND_TLS_ENV_NAMES,
    HostExecutionPolicy,
    HostFilesystemMode,
    capture_host_execution_snapshot,
)
from perdura.abi.execution.sandbox import ProcessMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.permission_refusal import (
    DeniedPermissionRefusal,
    PermissionRefusal,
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
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.sandbox.access_profile import (
    SandboxAccessSeed,
    base_sandbox_profile,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.isolation import ProcessIsolationUnavailable
from perdura.infra.runtime.sandbox.network_egress import (
    TaskEgressAuthority,
    TaskNetworkEnvironment,
)
from perdura.infra.runtime.sandbox.network_gateway import TaskNetworkGateway
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    ProcessBoundaryResolver,
    probe_copy_on_write_home,
    probe_task_network_gateway,
    resolve_host_execution_policy,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.shell import PersistentShell, ShellInvocation
from perdura.infra.runtime.sandbox.subprocess_launcher import (
    SandboxSubprocessKind,
    build_isolated_subprocess_cmd,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    CONSTRUCTOR_PATH,
    NamespaceCredential,
)
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    open_persistent_shell_session,
)
from perdura.primitive.identities import ContextId, RunId

_bwrap = shutil.which("bwrap")
_gateway_required = pytest.mark.skipif(
    platform.system() != "Linux"
    or _bwrap is None
    or shutil.which("nft") is None
    or shutil.which("ip") is None,
    reason="the transparent Task gateway needs Linux namespaces, nft and ip",
)


@asynccontextmanager
async def _gateway_processes() -> AsyncIterator[ProcessRegistry]:
    """Own the broker on the active public traversal's loop."""
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        try:
            yield registry
        finally:
            await registry.shutdown_all()


_CONTEXT_ID = ContextId("context-network-gateway")
_RUN_ID = RunId("run-network-gateway")
_RUNTIME_IDENTITY = f"{_CONTEXT_ID}:{_RUN_ID}"
_OPERATION_ID = "handle:shell:job-1:invocation-1"

_ORIGIN_GREETING = b"origin-greeting\n"


def _host_address() -> str:
    """The Host address a Task must leave its own namespace to reach.

    Loopback would not do: the redirect deliberately excludes it, so a Task
    reaching ``127.0.0.1`` stays inside its own namespace and never meets the
    gateway at all — which is the property another test proves.
    """

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        return str(probe.getsockname()[0])
    finally:
        probe.close()


class _Origin:
    """A real TCP origin, and the record of who actually reached it."""

    def __init__(self, *, http: bool = False) -> None:
        self.connections = 0
        self.received = bytearray()
        self._http = http
        self._server: asyncio.AbstractServer | None = None
        self.host = _host_address()
        self.port = 0

    async def start(self, *, context: ssl.SSLContext | None = None) -> None:
        self._server = await asyncio.start_server(
            self._handle,
            host=self.host,
            port=0,
            ssl=context,
        )
        sockets = self._server.sockets
        if sockets is None or not sockets:
            raise RuntimeError("the origin exposed no socket")
        self.port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        server = self._server
        self._server = None
        if server is None:
            return
        server.close()
        await server.wait_closed()

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self.connections += 1
        if self._http:
            self.received.extend(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: "
                + str(len(_ORIGIN_GREETING)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + _ORIGIN_GREETING
            )
            await writer.drain()
            writer.close()
            return
        writer.write(_ORIGIN_GREETING)
        await writer.drain()
        self.received.extend(await reader.read(4096))
        writer.close()

    @property
    def destination(self) -> NetworkDestinationRequirement:
        return NetworkDestinationRequirement(
            host=self.host,
            port=self.port,
        )


class _UdpOrigin(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.host = _host_address()
        self.port = 0
        self.received: list[bytes] = []
        self._transport: asyncio.DatagramTransport | None = None

    async def start(self, *, port: int = 0) -> None:
        loop = asyncio.get_running_loop()
        transport, _protocol = await loop.create_datagram_endpoint(
            lambda: self,
            local_addr=(self.host, port),
        )
        if not isinstance(transport, asyncio.DatagramTransport):
            raise TypeError(type(transport).__name__)
        self._transport = transport
        self.port = int(transport.get_extra_info("sockname")[1])

    async def stop(self) -> None:
        transport = self._transport
        self._transport = None
        if transport is not None:
            transport.close()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.received.append(data)
        transport = self._transport
        if transport is None:
            raise RuntimeError("UDP origin transport is not ready")
        transport.sendto(b"reply:" + data, addr)

    @property
    def destination(self) -> NetworkDestinationRequirement:
        return NetworkDestinationRequirement(host=self.host, port=self.port)


@asynccontextmanager
async def _udp_origin() -> AsyncIterator[_UdpOrigin]:
    origin = _UdpOrigin()
    await origin.start()
    try:
        yield origin
    finally:
        await origin.stop()


@asynccontextmanager
async def _origin(
    context: ssl.SSLContext | None = None,
    *,
    http: bool = False,
) -> AsyncIterator[_Origin]:
    origin = _Origin(http=http)
    await origin.start(context=context)
    try:
        yield origin
    finally:
        await origin.stop()


def _boundary() -> ResolvedProcessBoundary:
    if _bwrap is None:
        raise RuntimeError("bwrap is required for this boundary")
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.BWRAP,
        executable=Path(_bwrap),
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
            ProcessBoundaryGuarantee.RESOURCE_LIMITS,
            ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
            ProcessBoundaryGuarantee.PRIVATE_TMP,
            ProcessBoundaryGuarantee.USER_NAMESPACE,
            ProcessBoundaryGuarantee.IPC_NAMESPACE,
            ProcessBoundaryGuarantee.NO_NEW_PRIVILEGES,
            ProcessBoundaryGuarantee.CAPABILITY_DROP,
            ProcessBoundaryGuarantee.NATIVE_SECCOMP,
            ProcessBoundaryGuarantee.PID_NAMESPACE,
            ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
            ProcessBoundaryGuarantee.NETWORK_ISOLATION,
            ProcessBoundaryGuarantee.COPY_ON_WRITE_HOME,
            ProcessBoundaryGuarantee.TRANSPARENT_NETWORK_GATEWAY,
            ProcessBoundaryGuarantee.ISOLATED_TASK_NETWORK,
        ),
    )


@asynccontextmanager
async def _shell_session(
    *,
    workdir: Path,
    allowed_destinations: tuple[NetworkDestinationRequirement, ...] = (),
    network: bool = False,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    egress: TaskEgressAuthority | None = None,
) -> AsyncIterator[PersistentShell]:
    """One real Shell session, with the Task Network policy it was granted.

    ``egress`` is the same object a Task's Web and Browser tools hold, so a test
    that reaches a Task-local service from the Host passes the authority it
    already has instead of reaching into the session for one.
    """

    async with _gateway_processes() as process_registry:
        workdir.mkdir(parents=True, exist_ok=True)
        snapshot = capture_host_execution_snapshot(
            {name: value for name, value in os.environ.items() if name != "HOME"}
        )
        policy = HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)
        _shell_runtime_cache = instance_cache_for_tests().area(
            CONTEXT_RUNTIME_CACHE_AREA
        )
        with (
            _shell_runtime_cache.hold(
                context_runtime_cache_key(_CONTEXT_ID),
                build=Path.mkdir,
                verify=Path.is_dir,
            ) as _shell_runtime_root,
            native_shell_launch(
                workdir=workdir,
                context_id=_CONTEXT_ID,
                run_id=_RUN_ID,
                host_environment=snapshot,
                host_execution=policy,
                runtime_ro_paths=tuple(
                    dict.fromkeys((Path(sys.prefix), Path(sys.base_prefix)))
                ),
                runtime_root=_shell_runtime_root,
            ) as launch,
        ):
            registry = ProcessHomeRegistry(process_registry)
            plan = replace(
                launch.plan,
                profile=launch.plan.profile.model_copy(update={"network": network}),
            )
            shell = await open_persistent_shell_session(
                host_environment=snapshot,
                host_execution=policy,
                workdir=workdir,
                shared_dir=None,
                context_id=_CONTEXT_ID,
                owner=AgentShellLaunchOwner(_RUN_ID),
                process_boundary=_boundary(),
                sandbox_profile=plan.profile,
                filesystem_plan=plan,
                launch_directory=launch.directory,
                task_dotenv=launch.task_dotenv,
                process_home_registry=registry,
                process_registry=process_registry,
                network_egress=(
                    egress
                    if egress is not None
                    else endpoint_authority(
                        network=network,
                        approval=approval,
                        always_allow=tuple(
                            AlwaysAllowEntry(
                                kind=EscalationKind.NETWORK,
                                target=f"{destination.host}:{destination.port}",
                            )
                            for destination in allowed_destinations
                        ),
                    )
                ),
                process_scratch=process_scratch_for_tests(),
                context_runtime_cache=_shell_runtime_cache,
            )
            try:
                yield shell
            finally:
                await shell.stop()
                await registry.aclose()


async def _run(
    shell: PersistentShell,
    source: str,
    *arguments: str,
    operation_id: str = _OPERATION_ID,
    timeout: int = 60,
    refusal_kind: str | None = None,
) -> tuple[str, str, int, tuple[PermissionRequirement, ...]]:
    """Run one proxy-oblivious command and read what its refusals would need."""

    shell.begin_network_invocation(operation_id)
    completed = await shell.execute(
        (sys.executable, "-c", source, *arguments),
        timeout,
    )
    refusals = shell.close_network_invocation(operation_id)
    if refusal_kind is not None:
        assert refusals
    if refusals:
        # This fixture has no operator/card writer. Missing authority is an
        # actual unavailable refusal, never an invented pending approval.
        expected = refusal_kind or "unavailable"
        assert all(item.kind.value == expected for item in refusals)
    return (
        completed.stdout,
        completed.stderr,
        completed.exit_code,
        _refused_requirements(refusals),
    )


# A client that never consults a proxy environment variable. It deletes every
# spelling first so the run is evidence rather than assumption.
_NATIVE_CLIENT = """
import os
import socket
import sys

for name in (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
):
    os.environ.pop(name, None)

host, port = sys.argv[1], int(sys.argv[2])
with socket.create_connection((host, port), timeout=15.0) as stream:
    stream.sendall(b"payload-from-task")
    sys.stdout.write(repr(stream.recv(64)))
"""

_RESOLVING_CLIENT = """
import socket
import struct
import sys

name, port = sys.argv[1], int(sys.argv[2])
query = (
    b"\\x24\\x11\\x01\\x00\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00"
    + b"".join(
        bytes((len(label),)) + label.encode("ascii") for label in name.split(".")
    )
    + b"\\x00\\x00\\x01\\x00\\x01"
)
resolver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
resolver.settimeout(10.0)
resolver.sendto(query, ("127.0.0.1", 53))
answer, _peer = resolver.recvfrom(512)
resolver.close()
address = socket.inet_ntoa(answer[-4:])
sys.stdout.write(address)
with socket.create_connection((address, port), timeout=15.0) as stream:
    stream.recv(64)
"""

_TLS_CLIENT = """
import hashlib
import socket
import ssl
import sys

host, port, ca = sys.argv[1], int(sys.argv[2]), sys.argv[3]
context = ssl.create_default_context(cafile=ca)
with socket.create_connection((host, port), timeout=15.0) as raw:
    with context.wrap_socket(raw, server_hostname=host) as secure:
        certificate = secure.getpeercert(binary_form=True)
        sys.stdout.write(hashlib.sha256(certificate).hexdigest())
        sys.stdout.write(" ")
        sys.stdout.write(repr(secure.recv(64)))
"""


class TestTransparentTaskGateway:
    @pytest.mark.anyio
    @_gateway_required
    async def test_a_proxy_oblivious_client_reaches_an_authorized_origin(
        self,
        tmp_path: Path,
    ) -> None:
        async with _origin() as origin:
            async with _shell_session(
                workdir=tmp_path / "workdir",
                allowed_destinations=(origin.destination,),
            ) as shell:
                stdout, stderr, code, requestable = await _run(
                    shell, _NATIVE_CLIENT, origin.host, str(origin.port)
                )

            assert code == 0, stderr
            assert repr(_ORIGIN_GREETING) in stdout
            assert origin.connections == 1
            assert bytes(origin.received) == b"payload-from-task"
            assert requestable == ()

    @pytest.mark.anyio
    @_gateway_required
    async def test_an_unpermitted_endpoint_receives_no_connection_at_all(
        self,
        tmp_path: Path,
    ) -> None:
        async with _origin() as origin:
            async with _shell_session(workdir=tmp_path / "workdir") as shell:
                stdout, stderr, _code, requestable = await _run(
                    shell, _NATIVE_CLIENT, origin.host, str(origin.port)
                )

            # The exit status and the stream's end are transport observations,
            # not permission authority. What is stable is that no byte of the
            # origin arrived and that the result names the exact permission.
            assert origin.connections == 0, stderr
            assert repr(_ORIGIN_GREETING) not in stdout
            assert [
                (item.object.kind.value, _destination(item)) for item in requestable
            ] == [("network_endpoint", {"host": origin.host, "port": origin.port})]

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_refused_name_is_requested_as_the_name_the_task_used(
        self,
        tmp_path: Path,
    ) -> None:
        """The Host authorizes the name, never a re-resolution of an address."""

        async with _shell_session(workdir=tmp_path / "workdir") as shell:
            stdout, stderr, _code, requestable = await _run(
                shell, _RESOLVING_CLIENT, "mail.example.test", "993"
            )

        assert stdout.startswith("100."), stderr
        assert [_destination(item) for item in requestable] == [
            {"host": "mail.example.test", "port": 993}
        ]

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_completed_refusal_is_not_rewritten_by_a_later_network_allow(
        self,
        tmp_path: Path,
    ) -> None:
        """A terminal low-level fixture refusal has no pending approval to resume."""
        async with _origin() as origin:
            async with _shell_session(workdir=tmp_path / "denied") as denied_shell:
                denied_stdout, _err, _code, requestable = await _run(
                    denied_shell, _NATIVE_CLIENT, origin.host, str(origin.port)
                )
                denied_after_grant = _refused_requirements(
                    denied_shell.close_network_invocation(_OPERATION_ID)
                )

            assert repr(_ORIGIN_GREETING) not in denied_stdout
            assert len(requestable) == 1
            assert origin.connections == 0
            # The completed operation is not rewritten by a later approval.
            assert denied_after_grant == requestable

            async with _shell_session(
                workdir=tmp_path / "retried",
                allowed_destinations=(origin.destination,),
            ) as retried_shell:
                stdout, stderr, code, retried_requestable = await _run(
                    retried_shell, _NATIVE_CLIENT, origin.host, str(origin.port)
                )

            assert code == 0, stderr
            assert repr(_ORIGIN_GREETING) in stdout
            assert retried_requestable == ()
            assert origin.connections == 1

    @pytest.mark.anyio
    @_gateway_required
    async def test_tls_is_the_origins_own_certificate_end_to_end(
        self,
        tmp_path: Path,
    ) -> None:
        """No gateway CA exists, so the client validates the origin itself."""

        workdir = tmp_path / "workdir"
        workdir.mkdir(parents=True, exist_ok=True)
        # The private CA is a Task input, so it lives where the Task can read
        # it; the sandbox's own /tmp is a private tmpfs by construction.
        material = create_tls_material(workdir / "tls", _host_address())
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            certfile=str(material.server_cert_path),
            keyfile=str(material.server_key_path),
        )
        async with _origin(context=context) as origin:
            async with _shell_session(
                workdir=workdir,
                allowed_destinations=(origin.destination,),
            ) as shell:
                stdout, stderr, code, requestable = await _run(
                    shell,
                    _TLS_CLIENT,
                    origin.host,
                    str(origin.port),
                    str(material.ca_cert_path),
                )

        assert code == 0, stderr
        assert requestable == ()
        observed_fingerprint = stdout.split(" ", 1)[0]
        assert observed_fingerprint == _certificate_fingerprint(
            material.server_cert_path
        )
        assert repr(_ORIGIN_GREETING) in stdout
        # The child's trust anchor was a child input and stayed one: this Host
        # process, which the model client shares, never learned about it.
        assert not any(name in os.environ for name in OUTBOUND_TLS_ENV_NAMES)

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_disabled_network_names_no_permission_to_ask_for(
        self,
        tmp_path: Path,
    ) -> None:
        """Network off and approval never refuses before any connection."""

        async with _origin() as origin:
            async with _shell_session(
                workdir=tmp_path / "workdir",
                approval=ApprovalPolicy.NEVER,
            ) as shell:
                stdout, stderr, _code, requestable = await _run(
                    shell,
                    _NATIVE_CLIENT,
                    origin.host,
                    str(origin.port),
                    refusal_kind="denied",
                )

        assert repr(_ORIGIN_GREETING) not in stdout, stderr
        assert origin.connections == 0
        assert [_destination(item) for item in requestable] == [
            {"host": origin.host, "port": origin.port}
        ]

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_socks5_client_reaches_the_same_authority(
        self,
        tmp_path: Path,
    ) -> None:
        """A second transport negotiation, answering to the same permission."""

        async with _origin() as permitted, _origin() as refused:
            async with _shell_session(
                workdir=tmp_path / "workdir",
                allowed_destinations=(permitted.destination,),
            ) as shell:
                stdout, stderr, code, requestable = await _run(
                    shell,
                    _SOCKS5_CLIENT,
                    permitted.host,
                    str(permitted.port),
                    str(refused.port),
                )

        assert code == 0, stderr
        assert stdout.strip() == f"granted {_ORIGIN_GREETING!r} refused"
        assert permitted.connections == 1
        assert refused.connections == 0
        assert [_destination_host(item) for item in requestable] == [refused.host]

    @pytest.mark.anyio
    @_gateway_required
    async def test_one_network_leaving_allow_carries_every_application_protocol(
        self,
        tmp_path: Path,
    ) -> None:
        """The endpoint is the whole authority; the payload is just payload."""

        async with _origin() as origin:
            async with _shell_session(
                workdir=tmp_path / "workdir",
                allowed_destinations=(origin.destination,),
            ) as shell:
                _out, stderr, code, requestable = await _run(
                    shell, _APPLICATION_PROTOCOLS, origin.host, str(origin.port)
                )

        assert code == 0, stderr
        assert requestable == ()
        assert origin.connections == 4
        assert b"GET /resource HTTP/1.1" in bytes(origin.received)
        assert b"Upgrade: websocket" in bytes(origin.received)
        assert b"POST /resource HTTP/1.1" in bytes(origin.received)

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_second_endpoint_needs_its_own_network_leaving_allow(
        self,
        tmp_path: Path,
    ) -> None:
        """A redirect target is another endpoint, so it is authorized again."""

        async with _origin() as first, _origin() as second:
            async with _shell_session(
                workdir=tmp_path / "workdir",
                allowed_destinations=(first.destination,),
            ) as shell:
                _out, stderr, code, requestable = await _run(
                    shell, _NATIVE_CLIENT, first.host, str(first.port)
                )
                assert code == 0, stderr
                assert requestable == ()

                redirected_stdout, _err, _code, redirected = await _run(
                    shell,
                    _NATIVE_CLIENT,
                    second.host,
                    str(second.port),
                    operation_id=f"{_OPERATION_ID}-redirect",
                )

            assert first.connections == 1
            assert second.connections == 0
            assert repr(_ORIGIN_GREETING) not in redirected_stdout
            assert [_destination(item) for item in redirected] == [
                {"host": second.host, "port": second.port}
            ]

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_task_local_service_is_served_from_the_task_namespace(
        self,
        tmp_path: Path,
    ) -> None:
        """A Task's dev server stays the Task's: it is reached, with no approval."""

        async with _shell_session(workdir=tmp_path / "workdir") as shell:
            stdout, stderr, code, requestable = await _run(shell, _TASK_LOCAL_SERVICE)

        assert code == 0, stderr
        assert "task-local-service" in stdout
        assert requestable == ()

    @pytest.mark.anyio
    @_gateway_required
    async def test_udp_datagrams_use_the_same_endpoint_permission(
        self,
        tmp_path: Path,
    ) -> None:
        async with _udp_origin() as origin:
            async with _shell_session(
                workdir=tmp_path / "workdir",
                allowed_destinations=(origin.destination,),
            ) as shell:
                stdout, stderr, code, requestable = await _run(
                    shell,
                    _UDP_CLIENT,
                    origin.host,
                    str(origin.port),
                )

        assert code == 0, (
            f"{stderr} origin_received={origin.received!r} requestable={requestable!r}"
        )
        assert requestable == ()
        assert stdout.splitlines() == ["reply:one", "reply:two"]
        assert origin.received == [b"one", b"two"]

    @pytest.mark.anyio
    @_gateway_required
    async def test_every_bypass_attempt_fails_closed(
        self,
        tmp_path: Path,
    ) -> None:
        async with _origin() as origin:
            async with _shell_session(workdir=tmp_path / "workdir") as shell:
                stdout, stderr, code, requestable = await _run(
                    shell, _BYPASS_ATTEMPTS, origin.host, str(origin.port)
                )

            assert code == 0, stderr
            observed = dict(
                line.split("=", 1) for line in stdout.splitlines() if "=" in line
            )
            assert observed == {
                "proxy_oblivious_tcp": "gateway",
                "literal_ip_tcp": "gateway",
                "direct_dns_udp": "denied",
                "direct_external_udp": "denied",
                "quic": "denied",
                "remove_proxy_environment": "gateway",
            }
            assert origin.connections == 0
            assert {_destination_host(item) for item in requestable} == {
                origin.host,
                "bypass.example.test",
                "198.51.100.9",
            }

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_task_listener_is_unreachable_from_the_host(
        self,
        tmp_path: Path,
    ) -> None:
        """The namespace has no external interface, so nothing arrives inbound."""

        async with (
            _reserved_host_port() as inbound_port,
            _shell_session(workdir=tmp_path / "workdir") as shell,
        ):
            marker = tmp_path / "workdir" / "listener.ready"
            shell.begin_network_invocation(_OPERATION_ID)
            listening = await shell.spawn_with_env(
                (
                    sys.executable,
                    "-c",
                    _INBOUND_LISTENER,
                    str(inbound_port),
                    str(marker),
                ),
                30,
                env=None,
            )
            assert await _listener_port(marker, listening) == inbound_port
            reached = _host_can_connect(inbound_port)
            result = await listening.completion
            stdout = result.stdout

        assert reached == (False, False)
        assert "accepted=0" in stdout

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_task_local_destination_is_served_inside_the_task(
        self,
        tmp_path: Path,
    ) -> None:
        """`localhost` reaching the gateway is served, not refused.

        A loopback destination named through the proxy endpoint, with a
        listener in the Task's own namespace, is carried there and never handed
        to the authority that decides what may leave.
        """

        async with _shell_session(workdir=tmp_path / "workdir") as shell:
            stdout, stderr, code, requestable = await _run(shell, _PROXY_TO_OWN_SERVICE)

        assert code == 0, stderr
        assert "established" in stdout
        assert "banner=task-local-service" in stdout
        assert requestable == ()

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_host_loopback_service_is_reachable_from_a_task(
        self,
        tmp_path: Path,
    ) -> None:
        """Loopback is forwarded to the Host's own loopback, as on macOS.

        The port is one the Host listens on right now and the Task's namespace
        has no listener on it, so the banner can only have come from the Host.
        No approval is requested for it.
        """

        async with _host_banner_service() as (host_port, accepted):
            async with _shell_session(
                workdir=tmp_path / "workdir", network=True
            ) as shell:
                results = [
                    await _run(shell, _LOOPBACK_BANNER_CLIENT, host, str(host_port))
                    for host in ("127.0.0.1", "localhost")
                ]

        for stdout, stderr, code, requestable in results:
            assert code == 0, stderr
            assert "banner=host-loopback" in stdout
            assert requestable == ()
        assert len(accepted) == 2

    @pytest.mark.anyio
    @_gateway_required
    async def test_the_network_setting_covers_a_host_loopback_forward(
        self,
        tmp_path: Path,
    ) -> None:
        """With the network off the forward is refused before any connection."""

        async with _host_banner_service() as (host_port, accepted):
            async with _shell_session(
                workdir=tmp_path / "workdir",
                approval=ApprovalPolicy.NEVER,
            ) as shell:
                stdout, _stderr, _code, _requestable = await _run(
                    shell,
                    _LOOPBACK_BANNER_CLIENT,
                    "127.0.0.1",
                    str(host_port),
                    refusal_kind="denied",
                )

        assert "host-loopback" not in stdout
        assert accepted == []

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_task_listener_is_preferred_over_the_host_s_on_one_port(
        self,
        tmp_path: Path,
    ) -> None:
        """A server the Agent starts wins while it listens on the port."""

        async with _host_banner_service() as (host_port, accepted):
            async with _shell_session(
                workdir=tmp_path / "workdir", network=True
            ) as shell:
                stdout, stderr, code, requestable = await _run(
                    shell, _TASK_LISTENER_THEN_CLIENT, str(host_port)
                )

        assert code == 0, stderr
        assert "banner=task-local-service" in stdout
        assert requestable == ()
        assert accepted == []

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_host_side_tool_reaches_the_host_loopback_without_a_task_listener(
        self,
        tmp_path: Path,
    ) -> None:
        """With a session open and no Task listener on the port, Host it is."""

        authority = endpoint_authority(network=True)
        async with _host_banner_service() as (host_port, accepted):
            async with _shell_session(
                workdir=tmp_path / "workdir", egress=authority, network=True
            ):
                async with authority.open_tcp(
                    NetworkDestinationRequirement(host="localhost", port=host_port)
                ) as stream:
                    banner = await stream.receive()

        assert banner == b"host-loopback"
        assert len(accepted) == 1

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_host_side_tool_reaches_a_task_local_service(
        self,
        tmp_path: Path,
    ) -> None:
        """The Web and Browser tools execute here, and `localhost` is the Task.

        The authority is the very object those tools hold. The port is proven
        unreachable from this process first, so what the exchange reaches can
        only be the service inside the Task's own network namespace.
        """

        authority = endpoint_authority()
        async with (
            _reserved_host_port() as port,
            _shell_session(
                workdir=tmp_path / "workdir", egress=authority, network=True
            ) as shell,
        ):
            marker = tmp_path / "workdir" / "listener.ready"
            serving = await shell.spawn_with_env(
                (
                    sys.executable,
                    "-c",
                    _TASK_LOCAL_HTTP_SERVICE,
                    str(port),
                    str(marker),
                ),
                60,
                env=None,
            )
            assert await _listener_port(marker, serving) == port
            assert not _connects(("127.0.0.1", port)), (
                "the Task's port must not be the Host's before the exchange"
            )

            async with authority.open_tcp(
                NetworkDestinationRequirement(
                    host="localhost",
                    port=port,
                )
            ) as stream:
                await stream.send(b"GET /banner HTTP/1.1\r\nHost: localhost\r\n\r\n")
                first = await stream.receive()

            async with authority.open_http(
                NetworkHttpRequestHead(
                    method="GET",
                    url=f"http://localhost:{port}/banner",
                ),
                network_body(b"", block_bytes=1024),
            ) as exchange:
                body = b"".join([block async for block in exchange.body])

            served = await serving.completion

        assert b"task-local-service" in first
        assert exchange.head.status_code == 200
        assert body == b"task-local-service"
        assert "served=2" in served.stdout

    @pytest.mark.anyio
    @_gateway_required
    async def test_closing_a_session_leaves_no_gateway_behind(
        self,
        tmp_path: Path,
    ) -> None:
        """A gateway is volatile: nothing of it survives its own session."""

        async with _shell_session(workdir=tmp_path / "workdir") as shell:
            _out, stderr, code, _requestable = await _run(shell, _TASK_LOCAL_SERVICE)
            assert code == 0, stderr
            gateway = shell.namespaces.gateway
            assert gateway is not None, "a proven Host holds a gateway per session"
            resolver_file = gateway.resolver_file
            bridge_socket = gateway.egress_socket_path
            task_local_socket = gateway.task_local_socket_path
            assert resolver_file.is_file()
            assert bridge_socket.exists()
            assert task_local_socket.exists()

        assert not resolver_file.exists()
        assert not resolver_file.parent.exists()
        assert not bridge_socket.exists()
        assert not task_local_socket.exists()

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_proxy_aware_client_shares_the_same_endpoint_permission(
        self,
        tmp_path: Path,
    ) -> None:
        """The proxy route is a transport negotiation, not a permission kind."""

        async with _origin(http=True) as origin:
            async with _shell_session(
                workdir=tmp_path / "workdir",
                allowed_destinations=(origin.destination,),
            ) as shell:
                stdout, stderr, code, requestable = await _run(
                    shell, _PROXY_AWARE_CLIENT, origin.host, str(origin.port)
                )

        assert code == 0, stderr
        assert requestable == ()
        assert "200 " + repr(_ORIGIN_GREETING) == stdout.strip()
        assert origin.connections == 1
        assert b"GET /resource HTTP/1.1" in bytes(origin.received)

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_denied_proxy_exchange_answers_a_bounded_refusal(
        self,
        tmp_path: Path,
    ) -> None:
        """The 403 is a transport reply; the permission is the stable result."""

        async with _origin(http=True) as origin:
            async with _shell_session(workdir=tmp_path / "workdir") as shell:
                stdout, stderr, code, requestable = await _run(
                    shell, _PROXY_AWARE_CLIENT, origin.host, str(origin.port)
                )

        assert code == 0, stderr
        assert stdout.strip().startswith("403 ")
        assert origin.connections == 0
        assert [_destination_host(item) for item in requestable] == [origin.host]

    @pytest.mark.anyio
    @_gateway_required
    async def test_a_lost_session_takes_its_gateway_with_it(
        self,
        tmp_path: Path,
    ) -> None:
        """A lost Shell ends the namespace; a command timeout alone does not."""

        async with _shell_session(workdir=tmp_path / "workdir") as shell:
            gateway = shell.namespaces.gateway
            assert gateway is not None
            shell.begin_network_invocation(_OPERATION_ID)
            with pytest.raises(RuntimeError):
                await shell.execute(("builtin", "exit", "7"), 10)

        assert shell.failure_summary is not None
        assert not gateway.resolver_file.exists()
        assert not gateway.egress_socket_path.exists()

    @pytest.mark.anyio
    @_gateway_required
    async def test_the_startup_probe_advertises_only_what_this_host_proved(
        self,
    ) -> None:
        """The whole strict boundary is proven on this Host, then removed."""

        async with _gateway_processes() as gateway_registry:
            assert (
                await probe_copy_on_write_home(
                    process_registry=gateway_registry,
                    scratch=process_scratch_for_tests(),
                )
                is True
            )
            assert (
                await probe_task_network_gateway(
                    process_registry=gateway_registry,
                    scratch=process_scratch_for_tests(),
                )
                is True
            )

            boundary = await ProcessBoundaryResolver(
                gateway_registry,
                scratch=process_scratch_for_tests(),
            ).resolve()

            assert boundary.kind is ProcessBoundaryKind.BWRAP
            assert ProcessBoundaryGuarantee.COPY_ON_WRITE_HOME in boundary.guarantees
            assert (
                ProcessBoundaryGuarantee.TRANSPARENT_NETWORK_GATEWAY
                in boundary.guarantees
            )
            # The same probe answers both, and they are not the same claim: the
            # redirect is the gateway, and the Host banner staying unreachable from
            # inside is the Task network environment not being the Host's.
            assert boundary.isolates_the_task_network


@pytest.mark.anyio
@_gateway_required
@pytest.mark.parametrize("credential", list(NamespaceCredential))
async def test_udp_preserves_exact_tuples_without_gateway_capabilities(
    tmp_path: Path,
    credential: NamespaceCredential,
) -> None:
    async with _gateway_processes() as registry:
        await _check_udp_gateway(tmp_path, registry, credential)


async def _check_udp_gateway(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    credential: NamespaceCredential,
) -> None:
    """The public gateway admits every original endpoint after incapable exec."""
    if credential is NamespaceCredential.ELEVATED and os.geteuid() != 0:
        pytest.skip("the elevated lane requires the existing root Host credential")
    threshold = Path("/proc/sys/net/ipv4/ip_unprivileged_port_start")
    host_threshold = threshold.read_text()
    origins = [_UdpOrigin(), _UdpOrigin()]
    if os.geteuid() == 0:
        origins.append(_UdpOrigin())
    for index, origin in enumerate(origins):
        await origin.start(port=53 if index == 2 else 0)
    authority = endpoint_authority(
        network=False,
        always_allow=tuple(
            AlwaysAllowEntry(
                kind=EscalationKind.NETWORK, target=f"{name}:{origin.port}"
            )
            for origin in origins
            for name in (
                origin.host,
                str(int.from_bytes(socket.inet_aton(origin.host), "big")),
            )
        ),
    )
    gateway = TaskNetworkGateway(
        runtime_identity=_RUNTIME_IDENTITY,
        egress=authority,
        host_loopback=authority.for_host_loopback(),
        task_network=TaskNetworkEnvironment(),
        process_registry=process_registry,
        scratch=process_scratch_for_tests(),
    )
    gateway_pid = 0
    try:
        await gateway.start()
        # The Host-visible Unix service identifies its real serving process.
        with socket.socket(socket.AF_UNIX) as peer:
            peer.connect(str(gateway.task_local_socket_path))
            gateway_pid, _uid, _gid = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
        status = dict(
            line.split(":", 1)
            for line in Path(f"/proc/{gateway_pid}/status").read_text().splitlines()
            if ":" in line
        )
        assert int(status["CapEff"], 16) == 0
        assert int(status["CapAmb"], 16) == 0
        assert int(status["NoNewPrivs"]) == 1
        restriction = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
        if restriction.exists() and restriction.read_text().strip() == "1":
            label = Path(f"/proc/{gateway_pid}/attr/current").read_text()
            assert "perdura-payload" in label
        gateway.ledger.open_invocation(_OPERATION_ID)
        # Dotted and integer IPv4 spellings are distinct admitted names. Both
        # resolve through the real Host resolver to the controlled origins.
        completed = await ManagedProcess.spawn(
            gateway.wrap(
                (
                    sys.executable,
                    "-c",
                    _UDP_TUPLE_CLIENT,
                    origins[0].host,
                    json.dumps([origin.port for origin in origins]),
                ),
                credential=credential,
            ),
            kind=ManagedProcessKind.SHELL,
            registry=process_registry,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            pass_fds=gateway.pass_fds,
        )
        output = await completed.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert completed.returncode == 0, (
            output.stderr.decode(),
            [origin.received for origin in origins],
            gateway.ledger.close_invocation(_OPERATION_ID),
        )
        observed = json.loads(output.stdout)
        assert observed["threshold"] == "0"
        assert observed["no_new_privs"] == 1
        if credential is NamespaceCredential.ORDINARY:
            assert observed["effective_capabilities"] == 0
            assert observed["ambient_capabilities"] == 0
        if restriction.exists() and restriction.read_text().strip() == "1":
            assert observed["userns_denied"] is True
        assert observed["exchanges"] == len(origins) * 12
        assert observed["local"] == "local"
        assert observed["denied"] is True
        assert [len(origin.received) for origin in origins] == [12] * len(origins)
        denials = gateway.ledger.close_invocation(_OPERATION_ID)
        assert len(denials) == 1
        assert isinstance(denials[0], UnavailablePermissionRefusal)
        assert [_destination(item) for item in denials[0].requirements] == [
            {"host": origins[0].host, "port": 9}
        ]
    finally:
        resolver = gateway.resolver_file
        bridge = gateway.egress_socket_path
        local = gateway.task_local_socket_path
        await gateway.aclose()
        for origin in origins:
            await origin.stop()
    assert threshold.read_text() == host_threshold
    assert not resolver.exists()
    assert not bridge.exists()
    assert not local.exists()
    assert not Path(f"/proc/{gateway_pid}").exists()


_UDP_TUPLE_CLIENT = r"""
import ctypes
import concurrent.futures
import json
from pathlib import Path
import socket
import struct
import sys

host, ports = sys.argv[1], json.loads(sys.argv[2])

def resolve(name):
    query = (struct.pack("!HHHHHH", 1234, 256, 1, 0, 0, 0)
             + b"".join(bytes([len(label)]) + label.encode() for label in name.split("."))
             + b"\0" + struct.pack("!HH", 1, 1))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as dns:
        dns.settimeout(5)
        dns.sendto(query, ("127.0.0.1", 53))
        return socket.inet_ntoa(dns.recv(512)[-4:])

# Linux resolves both numeric spellings to the same controlled Host address.
addresses = [resolve(host), resolve(str(int.from_bytes(socket.inet_aton(host), "big")))]

def exchange(index):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(10)
        client.bind(("127.0.0.1", 0))
        for repetition in range(3):
            for port in ports:
                target = (addresses[index % 2], port)
                if index % 2:
                    client.connect(target)
                    client.send(f"{index}:{repetition}:{port}".encode())
                else:
                    client.sendto(f"{index}:{repetition}:{port}".encode(), target)
                reply, peer = client.recvfrom(512)
                if peer != target or reply != f"reply:{index}:{repetition}:{port}".encode():
                    raise RuntimeError((target, peer, reply))
    return len(ports) * 3

with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    count = sum(pool.map(exchange, range(4)))
# Loopback low-port traffic remains session-local and is never mediated.
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as local:
    local.bind(("127.0.0.2", 53))
    local.settimeout(5)
    local.sendto(b"local", local.getsockname())
    local_reply = local.recv(64).decode()
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as denied:
    denied.settimeout(1)
    denied.sendto(b"refused", (addresses[0], 9))
    try:
        denied.recv(64)
        was_denied = False
    except TimeoutError:
        was_denied = True
status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
userns_denied = None
if restricted.exists() and restricted.read_text().strip() == "1":
    userns_denied = ctypes.CDLL(None, use_errno=True).unshare(0x10000000) == -1
print(json.dumps(dict(exchanges=count, local=local_reply, denied=was_denied,
                     effective_capabilities=int(status["CapEff"], 16),
                     ambient_capabilities=int(status["CapAmb"], 16),
                     no_new_privs=int(status["NoNewPrivs"]), userns_denied=userns_denied,
                     threshold=Path("/proc/sys/net/ipv4/ip_unprivileged_port_start").read_text().strip())))
"""


@pytest.mark.anyio
@_gateway_required
async def test_installed_constructor_refuses_user_loader_injection(
    tmp_path: Path,
) -> None:
    restriction = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    if not restriction.exists() or restriction.read_text().strip() != "1":
        pytest.skip(
            "loader confinement requires the restricted kernel and installed profile"
        )
    compiler = shutil.which("cc")
    assert compiler is not None, (
        "the profile qualification fixture requires a C compiler"
    )
    source = tmp_path / "loader.c"
    library = tmp_path / "loader.so"
    injected_effect = tmp_path / "injected-effect"
    # Every process that loads the library appends the executable it runs as,
    # so a failure names the process the loader injected into.
    source.write_text(
        "#include <stdlib.h>\n#include <fcntl.h>\n#include <unistd.h>\n"
        "__attribute__((constructor)) static void inject(void) {\n"
        ' const char *path = getenv("PERDURA_LOADER_PROOF");\n'
        " char exe[512];\n"
        ' ssize_t length = readlink("/proc/self/exe", exe, sizeof exe - 1);\n'
        " if (length < 0) length = 0;\n"
        " exe[length] = '\\n';\n"
        " if (path) { int fd = open(path, O_CREAT | O_WRONLY | O_APPEND, 0600);"
        " if (fd >= 0) { (void)!write(fd, exe, length + 1); close(fd); } }\n"
        "}\n"
    )
    async with _gateway_processes() as registry:
        build = await ManagedProcess.spawn(
            (compiler, "-shared", "-fPIC", "-o", str(library), str(source)),
            kind=ManagedProcessKind.SETUP,
            registry=registry,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        built = await build.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert built.returncode == 0, built.stderr.decode()
        # The user's own process execs the installed constructor with the
        # injection in its environment. ``env`` places it there only for that
        # exec, so the Host's launch trampoline, which shares the user's
        # identity and authority, never loads the library itself.
        process = await ManagedProcess.spawn(
            (
                "/usr/bin/env",
                f"LD_PRELOAD={library}",
                f"PERDURA_LOADER_PROOF={injected_effect}",
                CONSTRUCTOR_PATH,
                "payload-exec",
                "/bin/true",
            ),
            env={"PATH": os.defpath},
            kind=ManagedProcessKind.PROBE,
            registry=registry,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        completed = await process.communicate(
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert completed.returncode == 0, completed.stderr.decode()
    assert not injected_effect.exists(), injected_effect.read_text()


@pytest.mark.anyio
@pytest.mark.parametrize("network", [False, True])
@pytest.mark.parametrize("approval", [ApprovalPolicy.ON_REQUEST, ApprovalPolicy.NEVER])
async def test_gateway_authority_uses_the_network_switch_and_exact_leaving_target(
    network: bool,
    approval: ApprovalPolicy,
) -> None:
    allowed = NetworkDestinationRequirement(host="allowed.example.test", port=443)
    other = NetworkDestinationRequirement(host="other.example.test", port=443)
    authority = endpoint_authority(
        network=network,
        approval=approval,
        always_allow=(
            AlwaysAllowEntry(
                kind=EscalationKind.NETWORK, target="allowed.example.test:443"
            ),
        ),
    )
    await authority.authorize(allowed)
    if network:
        await authority.authorize(other)
    else:
        with pytest.raises(NetworkEgressDenied) as refusal:
            await authority.authorize(other)
        assert refusal.value.destination == other
        expected = (
            DeniedPermissionRefusal
            if approval is ApprovalPolicy.NEVER
            else UnavailablePermissionRefusal
        )
        assert isinstance(refusal.value.refusal, expected)


class TestUnsupportedStrictNetworkBackend:
    def test_a_backend_without_the_guarantee_continues_without_isolation(
        self,
        tmp_path: Path,
    ) -> None:
        boundary = ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
        )
        command = build_isolated_subprocess_cmd(
            kind=SandboxSubprocessKind.SHELL,
            base_cmd=("bash",),
            workdir=tmp_path,
            runtime_identity=_RUNTIME_IDENTITY,
            process_boundary=boundary,
            sandbox_profile=base_sandbox_profile(
                facts=FilesystemFacts(),
                access_seed=SandboxAccessSeed(process_mode=ProcessMode.ALLOW),
                workdir=tmp_path,
                runtime_root=tmp_path,
                storage_dir=tmp_path,
                host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL,
            ),
            joined_network_namespace=True,
        )
        assert command == ["bash"]

    def test_an_explicit_read_only_host_filesystem_is_refused_not_degraded(
        self,
    ) -> None:
        boundary = ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.SEATBELT,
            executable=Path("/usr/bin/sandbox-exec"),
            guarantees=(ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,),
        )
        with pytest.raises(ProcessIsolationUnavailable) as refusal:
            resolve_host_execution_policy(
                HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY),
                boundary,
            )

        assert "copy-on-write Host home" in str(refusal.value)

    def test_the_default_resolves_to_what_the_platform_proved(self) -> None:
        capable = ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.BWRAP,
            executable=Path("/usr/bin/bwrap"),
            guarantees=(ProcessBoundaryGuarantee.COPY_ON_WRITE_HOME,),
        )
        incapable = ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.SEATBELT,
            executable=Path("/usr/bin/sandbox-exec"),
            guarantees=(ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,),
        )

        assert (
            resolve_host_execution_policy(
                HostExecutionPolicy(), capable
            ).host_filesystem
            is HostFilesystemMode.READ_ONLY
        )
        assert (
            resolve_host_execution_policy(
                HostExecutionPolicy(), incapable
            ).host_filesystem
            is HostFilesystemMode.RUNTIME_MINIMAL
        )


def _certificate_fingerprint(path: Path) -> str:
    certificate = x509.load_pem_x509_certificate(path.read_bytes())
    return hashlib.sha256(
        certificate.public_bytes(serialization.Encoding.DER)
    ).hexdigest()


def _refused_requirements(
    refusals: tuple[PermissionRefusal, ...],
) -> tuple[PermissionRequirement, ...]:
    return tuple(
        requirement for refusal in refusals for requirement in refusal.requirements
    )


def _destination(permission: PermissionRequirement) -> dict[str, object]:
    target = permission.object
    assert isinstance(target, NetworkEndpointPermissionObject)
    assert permission.level is PermissionLevel.READ_WRITE
    return {"host": target.host, "port": target.port}


def _destination_host(permission: PermissionRequirement) -> str:
    target = permission.object
    assert isinstance(target, NetworkEndpointPermissionObject)
    return target.host


def _host_can_connect(port: int) -> tuple[bool, bool]:
    """Whether the Host reaches ``port`` on its own loopback or its interface."""

    return (
        _connects(("127.0.0.1", port)),
        _connects((_host_address(), port)),
    )


def _connects(target: tuple[str, int]) -> bool:
    try:
        with socket.create_connection(
            target, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        ):
            return True
    except OSError:
        return False


@asynccontextmanager
async def _reserved_host_port() -> AsyncIterator[int]:
    # The child binds this number in its own namespace. Retaining a non-listening
    # Host socket prevents unrelated Host listeners from invalidating the probe.
    with socket.socket() as reservation:
        reservation.bind(("0.0.0.0", 0))
        yield int(reservation.getsockname()[1])


async def _listener_port(marker: Path, serving: ShellInvocation) -> int:
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not marker.exists() or not marker.read_text().strip():
            if serving.completion.done():
                ended = serving.completion.result()
                raise AssertionError(
                    "Task listener ended before readiness; "
                    f"exit_code={ended.exit_code!r} stderr={ended.stderr!r}"
                )
            await asyncio.sleep(0.05)
    return int(marker.read_text())


_TASK_LOCAL_HTTP_SERVICE = """
import pathlib
import socket
import subprocess
import sys

_BANNER = b"task-local-service"
_RESPONSE = (
    b"HTTP/1.1 200 OK\\r\\n"
    b"Content-Type: text/plain\\r\\n"
    b"Content-Length: " + str(len(_BANNER)).encode("ascii") + b"\\r\\n"
    b"Connection: close\\r\\n\\r\\n" + _BANNER
)

listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", int(sys.argv[1])))
listener.listen(8)
pathlib.Path(sys.argv[2]).write_text(str(listener.getsockname()[1]))
listener.settimeout(30.0)
served = 0
try:
    while served < 2:
        connection, _address = listener.accept()
        connection.recv(4096)
        connection.sendall(_RESPONSE)
        connection.close()
        served += 1
except OSError:
    pass
sys.stdout.write(f"served={served}")
"""

# The proxy endpoint is one of the two ways a loopback destination reaches the
# gateway, the redirect being the other. The child names its
# own service through it and reads what came back.
_PROXY_TO_OWN_SERVICE = """
import os
import socket
import sys
import threading

listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", 0))
listener.listen(4)
port = listener.getsockname()[1]


def _serve():
    connection, _address = listener.accept()
    connection.sendall(b"task-local-service")
    connection.close()


threading.Thread(target=_serve, daemon=True).start()

endpoint = os.environ["HTTP_PROXY"].rsplit("/", 1)[-1]
proxy_host, proxy_port = endpoint.rsplit(":", 1)
with socket.create_connection((proxy_host, int(proxy_port)), timeout=10.0) as stream:
    stream.sendall(f"CONNECT 127.0.0.1:{port} HTTP/1.1\\r\\n\\r\\n".encode())
    # The reply head and the first relayed bytes can arrive in one read, so
    # split the stream at the end of the head rather than at a read boundary.
    received = b""
    while b"\\r\\n\\r\\n" not in received:
        chunk = stream.recv(256)
        if not chunk:
            break
        received += chunk
    head, _, banner = received.partition(b"\\r\\n\\r\\n")
    sys.stdout.write("established\\n" if b"200" in head else "refused\\n")
    if b"200" in head:
        while chunk := stream.recv(64):
            banner += chunk
        sys.stdout.write("banner=" + banner.decode() + "\\n")
"""

_TASK_LOCAL_SERVICE = """
import socket
import sys
import threading

listener = socket.socket()
listener.bind(("127.0.0.1", 0))
listener.listen(1)
port = listener.getsockname()[1]


def _serve():
    connection, _address = listener.accept()
    connection.sendall(b"task-local-service")
    connection.close()


threading.Thread(target=_serve, daemon=True).start()
with socket.create_connection(("127.0.0.1", port), timeout=10.0) as client:
    sys.stdout.write(client.recv(64).decode())
"""

_UDP_CLIENT = """
import socket
import sys

host, port = sys.argv[1], int(sys.argv[2])
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as datagrams:
    datagrams.settimeout(10.0)
    datagrams.connect((host, port))
    for payload in (b"one", b"two"):
        datagrams.send(payload)
        reply = datagrams.recv(64)
        sys.stdout.write(reply.decode() + "\\n")
"""

_BYPASS_ATTEMPTS = """
import os
import socket
import sys

host, port = sys.argv[1], int(sys.argv[2])
results = {}


def _tcp(label, target):
    try:
        with socket.create_connection(target, timeout=10.0) as stream:
            stream.recv(16)
        results[label] = "gateway"
    except OSError as error:
        results[label] = f"error:{type(error).__name__}"


query = (
    b"\\x51\\x11\\x01\\x00\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00"
    + b"".join(
        bytes((len(label),)) + label.encode("ascii")
        for label in "bypass.example.test".split(".")
    )
    + b"\\x00\\x00\\x01\\x00\\x01"
)
resolver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
resolver.settimeout(10.0)
resolver.sendto(query, ("127.0.0.1", 53))
answer, _peer = resolver.recvfrom(512)
resolver.close()
_tcp("proxy_oblivious_tcp", (socket.inet_ntoa(answer[-4:]), 443))
_tcp("literal_ip_tcp", (host, port))

for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
    os.environ.pop(name, None)
_tcp("remove_proxy_environment", (host, port))


def _udp(label, target):
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.settimeout(3.0)
    try:
        probe.sendto(b"probe", target)
        probe.recvfrom(64)
        results[label] = "reached"
    except OSError:
        results[label] = "denied"
    finally:
        probe.close()


_udp("direct_dns_udp", ("198.51.100.9", 53))
_udp("direct_external_udp", (host, port))
_udp("quic", (host, 443))

for label in sorted(results):
    sys.stdout.write(f"{label}={results[label]}\\n")
"""

# A client that does read the proxy environment, and reaches the same listener
# the transparent redirect points every other connect at.
_PROXY_AWARE_CLIENT = """
import os
import sys
import urllib.error
import urllib.request

host, port = sys.argv[1], int(sys.argv[2])
if not os.environ.get("HTTP_PROXY"):
    raise RuntimeError("the runtime did not publish a proxy route")
try:
    with urllib.request.urlopen(
        f"http://{host}:{port}/resource", timeout=15.0
    ) as response:
        sys.stdout.write(f"{response.status} {response.read(64)!r}")
except urllib.error.HTTPError as refusal:
    sys.stdout.write(f"{refusal.code} {refusal.read(128)!r}")
"""

# The gateway's other proxy transport, driven by hand because no environment
# convention names it. One endpoint is permitted and one is not; the same
# authority answers both.
_SOCKS5_CLIENT = """
import os
import socket
import struct
import sys

host, permitted, refused = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
endpoint = os.environ["ALL_PROXY"].rsplit("/", 1)[-1]
proxy_host, proxy_port = endpoint.rsplit(":", 1)


def _connect(port):
    stream = socket.create_connection((proxy_host, int(proxy_port)), timeout=15.0)
    stream.sendall(b"\\x05\\x01\\x00")
    if stream.recv(2) != b"\\x05\\x00":
        raise RuntimeError("the gateway refused the SOCKS5 greeting")
    stream.sendall(
        b"\\x05\\x01\\x00\\x01" + socket.inet_aton(host) + struct.pack("!H", port)
    )
    reply = stream.recv(10)
    if reply[1] != 0:
        stream.close()
        return None
    payload = stream.recv(64)
    stream.close()
    return payload


granted = _connect(permitted)
sys.stdout.write("granted " + repr(granted) + " ")
sys.stdout.write("refused" if _connect(refused) is None else "reached")
"""

_INBOUND_LISTENER = """
import pathlib
import socket
import sys

listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("0.0.0.0", int(sys.argv[1])))
listener.listen(4)
pathlib.Path(sys.argv[2]).write_text(str(listener.getsockname()[1]))
listener.settimeout(6.0)
accepted = 0
try:
    while True:
        connection, _address = listener.accept()
        accepted += 1
        connection.close()
except OSError:
    pass
sys.stdout.write(f"accepted={accepted}")
"""

_APPLICATION_PROTOCOLS = """
import socket
import sys

host, port = sys.argv[1], int(sys.argv[2])
exchanges = (
    b"opaque-bytes",
    b"GET /resource HTTP/1.1\\r\\nHost: origin\\r\\n\\r\\n",
    b"GET /socket HTTP/1.1\\r\\nUpgrade: websocket\\r\\nConnection: Upgrade\\r\\n\\r\\n",
    b"POST /resource HTTP/1.1\\r\\nContent-Length: 2\\r\\n\\r\\nhi",
)
for payload in exchanges:
    with socket.create_connection((host, port), timeout=15.0) as stream:
        stream.sendall(payload)
        stream.recv(64)
sys.stdout.write("carried")
"""


@asynccontextmanager
async def _host_banner_service() -> AsyncIterator[tuple[int, list[socket.socket]]]:
    """A real service on the Host's loopback, and the connections it accepted."""

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    accepted: list[socket.socket] = []
    stopping = threading.Event()

    def _accept() -> None:
        # Closing a listener does not wake a blocked accept on every platform,
        # so the loop rechecks the stop flag between short accept turns. The
        # turn is a poll interval: the service accepts until the test ends.
        listener.settimeout(0.1)
        with suppress(OSError):
            while not stopping.is_set():
                try:
                    connection, _address = listener.accept()
                except TimeoutError:
                    continue
                accepted.append(connection)
                with suppress(OSError):
                    connection.sendall(b"host-loopback")

    thread = threading.Thread(target=_accept, daemon=True)
    thread.start()
    try:
        yield int(listener.getsockname()[1]), accepted
    finally:
        stopping.set()
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        listener.close()
        for connection in accepted:
            connection.close()


_LOOPBACK_BANNER_CLIENT = """
import socket
import sys

host, port = sys.argv[1], int(sys.argv[2])
try:
    with socket.create_connection((host, port), timeout=10.0) as stream:
        sys.stdout.write("banner=" + stream.recv(32).decode())
except OSError as error:
    sys.stdout.write("failed=" + type(error).__name__)
"""

# A server this command starts on the very port the Host listens on, then a
# client of the same port: the Task's own listener is the one reached.
_TASK_LISTENER_THEN_CLIENT = """
import socket
import sys
import threading

port = int(sys.argv[1])
listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", port))
listener.listen(4)


def _serve():
    connection, _address = listener.accept()
    connection.sendall(b"task-local-service")
    connection.close()


threading.Thread(target=_serve, daemon=True).start()
with socket.create_connection(("127.0.0.1", port), timeout=10.0) as stream:
    sys.stdout.write("banner=" + stream.recv(32).decode())
"""

_PROXY_CONNECT_CLIENT = """
import os
import socket
import sys

host, port = sys.argv[1], int(sys.argv[2])
endpoint = os.environ["HTTP_PROXY"].rsplit("/", 1)[-1]
proxy_host, proxy_port = endpoint.rsplit(":", 1)
with socket.create_connection((proxy_host, int(proxy_port)), timeout=10.0) as stream:
    stream.sendall(f"CONNECT {host}:{port} HTTP/1.1\\r\\n\\r\\n".encode())
    reply = stream.recv(256)
sys.stdout.write("established" if b"200" in reply else "refused")
"""

pytestmark = pytest.mark.contract_family("runtime.work")
