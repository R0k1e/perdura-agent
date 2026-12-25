"""Host-side ownership of one Shell session's transparent Task gateway.

The gateway itself runs in its own process inside the Task's private network
namespace (``network_gateway_server``). This module is what the Host holds: the
Unix bridge the gateway's authorized streams arrive on, the Unix route back into
the Task's own network environment that a Host-side tool reaches a Task-local
service through, the descriptors a Task process needs to enter that namespace,
the ephemeral resolver file the sandbox presents as ``/etc/resolv.conf``, and the
ledger that remembers which invocation a refusal belongs to.

Nothing here decides a permission. ``TaskEgressAuthority`` on the other side of
the bridge is the only policy owner; this module observes the refusals it
already made so the executing Shell invocation can carry them.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import suppress
from pathlib import Path

from loguru import logger
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkEgressPort,
)
from perdura.abi.execution.network_proxy import StreamingProxyConnection
from perdura.abi.execution.process_environment import (
    OPENSSL_CERTIFICATE_FILE_ENV_NAME,
    OUTBOUND_TLS_DIRECTORY_ENV_NAME,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenialEvent, NetworkEgressDenied
from perdura.abi.plugin.permission_refusal import (
    PermissionRefusal,
)
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.runtime.process_scratch import ProcessScratch
from perdura.infra.runtime.sandbox.isolation import ProcessIsolationUnavailable
from perdura.infra.runtime.sandbox.network_egress import TaskNetworkEnvironment
from perdura.infra.runtime.sandbox.network_egress_transport import (
    UnixEgressClient,
    UnixEgressServer,
)
from perdura.infra.runtime.sandbox.network_gateway_server import GATEWAY_ADDRESS
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    ABSENT_DESCRIPTOR,
    ARGV_SEPARATOR,
    CONSTRUCTOR_PATH,
    GATEWAY_SETUP_COMMAND,
    NamespaceCredential,
)
from perdura.infra.runtime.sandbox.task_namespace_launch import (
    descriptor_argument,
    join_command,
)
from perdura.infra.runtime.sandbox.temp_root import (
    allocate_sandbox_socket_path,
)
from pydantic import ValidationError

_SERVER_MODULE = "perdura.infra.runtime.sandbox.network_gateway_server"
_RESOLVER_CONTENTS = f"nameserver {GATEWAY_ADDRESS}\noptions ndots:0\n"
_RESOLVER_FILENAME = "resolv.conf"
_READY_EVENT = "ready"


class TaskNetworkGatewayUnavailable(ProcessIsolationUnavailable):
    """This host cannot hold a transparent Task process gateway.

    One typed family covers every way the strict network boundary cannot be
    satisfied, so a caller that refuses before spawn catches one name. There is
    no direct-network degradation: an unavailable gateway is a refusal.
    """


class TaskSessionHttpEgressProxy:
    """Seatbelt Shell HTTP realization over the existing Task authority."""

    def __init__(self, *, egress: NetworkEgressPort) -> None:
        self._egress = egress
        self._ledger = TaskEgressDenialLedger()
        self._server: asyncio.AbstractServer | None = None
        self._port: int | None = None
        self._proxy = StreamingProxyConnection(
            resolve_egress=lambda destination: self._egress,
            report_denial=self._record_denial,
        )

    @property
    def ledger(self) -> TaskEgressDenialLedger:
        return self._ledger

    @property
    def port(self) -> int:
        """The loopback port the started proxy listens on."""

        port = self._port
        if port is None:
            raise RuntimeError(
                "network_gateway.py:TaskSessionHttpEgressProxy.port: "
                "proxy was not started"
            )
        return port

    @property
    def proxy_environment(self) -> dict[str, str]:
        endpoint = f"http://127.0.0.1:{self.port}"
        return {
            "HTTP_PROXY": endpoint,
            "HTTPS_PROXY": endpoint,
            "NO_PROXY": "",
            "http_proxy": endpoint,
            "https_proxy": endpoint,
            "no_proxy": "",
        }

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._carry,
            host="127.0.0.1",
            port=0,
        )
        sockets = self._server.sockets
        if sockets is None or len(sockets) != 1:
            await self.aclose()
            raise RuntimeError(
                "network_gateway.py:TaskSessionHttpEgressProxy.start: expected "
                f"one listener; sockets={sockets!r}"
            )
        self._port = int(sockets[0].getsockname()[1])

    async def _carry(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            await self._proxy.carry(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    def _record_denial(self, endpoint: str, denied: NetworkEgressDenied) -> None:
        del endpoint
        self._ledger.record(denied)

    async def aclose(self) -> None:
        server = self._server
        self._server = None
        self._port = None
        if server is None:
            return
        server.close()
        await server.wait_closed()


class TaskEgressDenialLedger:
    """Which Shell invocation a refusal belongs to, for one session.

    The namespace is shared by every command of a session, so a refusal is
    attributed to every invocation whose execution window contains it. That is
    an upper bound rather than a guess. Every canonical refusal retains the
    actual requirements and pending approval identities the sole authority
    produced; this ledger neither decides permission nor opens another card.
    """

    def __init__(self) -> None:
        self._open: dict[str, dict[str, PermissionRefusal]] = {}
        self._closed: dict[str, tuple[PermissionRefusal, ...]] = {}

    def open_invocation(self, operation_id: str) -> None:
        self._open.setdefault(operation_id, {})

    def has_open_invocation(self) -> bool:
        return bool(self._open)

    def record(self, denial: NetworkEgressDenied) -> None:
        refusal = denial.refusal
        if refusal is None:
            return
        identity = refusal.model_dump_json()
        for pending in self._open.values():
            pending.setdefault(identity, refusal)

    def close_invocation(self, operation_id: str) -> tuple[PermissionRefusal, ...]:
        pending = self._open.pop(operation_id, None)
        if pending is not None:
            self._closed[operation_id] = tuple(pending.values())
        return self._closed.get(operation_id, ())


class TaskNetworkGateway:
    """One volatile gateway, owned for exactly as long as its Shell session."""

    def __init__(
        self,
        *,
        runtime_identity: str,
        egress: NetworkEgressPort,
        host_loopback: NetworkEgressPort,
        task_network: TaskNetworkEnvironment,
        user_namespace_fd: int = ABSENT_DESCRIPTOR,
        mount_namespace_fd: int = ABSENT_DESCRIPTOR,
        process_registry: ProcessRegistry | None = None,
        scratch: ProcessScratch,
    ) -> None:
        self._runtime_identity = runtime_identity
        self._egress = egress
        self._task_network = task_network
        self._user_namespace_fd = user_namespace_fd
        self._mount_namespace_fd = mount_namespace_fd
        self._process_registry = process_registry
        self._ledger = TaskEgressDenialLedger()
        self._socket_path = allocate_sandbox_socket_path("perdura-eg")
        self._task_local_socket_path = allocate_sandbox_socket_path("perdura-tl")
        self._host_loopback_socket_path = allocate_sandbox_socket_path("perdura-hl")
        self._resolver_root = scratch.directory("task-resolver-")
        self._server = UnixEgressServer(
            path=self._socket_path,
            authority=egress,
            denial_observer=self._ledger.record,
        )
        # A loopback connection the gateway cannot serve from the Task's own
        # namespace arrives here, and only here reaches the Host's loopback,
        # after the Host authority has admitted it.
        self._host_loopback_server = UnixEgressServer(
            path=self._host_loopback_socket_path,
            authority=host_loopback,
            denial_observer=self._ledger.record,
        )
        # The route back in. It is a client because the endpoint that reaches
        # the Task's own network environment can only be bound from inside it.
        self._task_local_route = UnixEgressClient(
            socket_path=self._task_local_socket_path,
            policy=DEFAULT_NETWORK_STREAM_POLICY,
        )
        self._process: ManagedProcess | None = None
        self._event_pump_task: asyncio.Task[None] | None = None
        self._network_namespace_fd: int | None = None
        self._gateway_user_namespace_fd: int | None = None
        self._port: int | None = None

    @property
    def ledger(self) -> TaskEgressDenialLedger:
        return self._ledger

    @property
    def resolver_file(self) -> Path:
        return self._resolver_root / _RESOLVER_FILENAME

    @property
    def egress_socket_path(self) -> Path:
        return self._socket_path

    @property
    def task_local_socket_path(self) -> Path:
        """Where the Task's own network environment answers the Host."""

        return self._task_local_socket_path

    @property
    def port(self) -> int:
        port = self._port
        if port is None:
            raise TaskNetworkGatewayUnavailable(
                "network_gateway.py:TaskNetworkGateway.port: the gateway has not "
                f"announced a listener yet; runtime_identity={self._runtime_identity!r}"
            )
        return port

    @property
    def proxy_environment(self) -> dict[str, str]:
        """The proxy route a proxy-aware client may use instead of the redirect.

        Removing these names cannot bypass mediation: they name the same
        listener the transparent redirect already points every TCP connect at.
        """

        endpoint = f"http://{GATEWAY_ADDRESS}:{self.port}"
        return {
            "HTTP_PROXY": endpoint,
            "HTTPS_PROXY": endpoint,
            "ALL_PROXY": endpoint,
            "NO_PROXY": "",
            "http_proxy": endpoint,
            "https_proxy": endpoint,
            "all_proxy": endpoint,
            "no_proxy": "",
        }

    @property
    def pass_fds(self) -> tuple[int, ...]:
        return tuple(
            descriptor
            for descriptor in (
                self._entry_user_namespace_fd(),
                self._mount_namespace_fd,
                self._require_network_namespace_fd(),
            )
            if descriptor != ABSENT_DESCRIPTOR
        )

    def wrap(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        credential: NamespaceCredential = NamespaceCredential.ORDINARY,
    ) -> tuple[str, ...]:
        return join_command(
            user_namespace_fd=self._entry_user_namespace_fd(),
            mount_namespace_fd=self._mount_namespace_fd,
            network_namespace_fd=self._require_network_namespace_fd(),
            credential=credential,
            argv=tuple(argv),
        )

    async def start(self) -> None:
        process_registry = self._process_registry
        if process_registry is None:
            raise RuntimeError("task network gateway requires a process registry")
        self.resolver_file.write_text(_RESOLVER_CONTENTS, encoding="utf-8")
        await self._server.start()
        await self._host_loopback_server.start()
        self._process = await ManagedProcess.spawn(
            (
                CONSTRUCTOR_PATH,
                GATEWAY_SETUP_COMMAND,
                descriptor_argument(self._user_namespace_fd),
                descriptor_argument(self._mount_namespace_fd),
                ARGV_SEPARATOR,
                sys.executable,
                "-m",
                _SERVER_MODULE,
                str(self._socket_path),
                str(self._host_loopback_socket_path),
                str(self._task_local_socket_path),
            ),
            kind=ManagedProcessKind.NETWORK_GATEWAY,
            env=self._gateway_process_environment(),
            # Never written: the gateway ends when this channel closes, and it
            # closes with this Host however the Host ends.
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            registry=process_registry,
            pass_fds=tuple(
                descriptor
                for descriptor in (self._user_namespace_fd, self._mount_namespace_fd)
                if descriptor != ABSENT_DESCRIPTOR
            ),
        )
        self._port = await self._await_ready(self._process)
        stdout = self._process.stdout
        if stdout is None:
            raise TaskNetworkGatewayUnavailable(
                "network_gateway.py:TaskNetworkGateway.start: the gateway "
                f"process lost its event stream; runtime_identity={self._runtime_identity!r}"
            )
        self._event_pump_task = asyncio.create_task(
            self._pump_events(stdout),
            name="task-network-gateway-events",
        )
        self._open_namespace_descriptors(self._process)
        self._task_network.publish(self._task_local_route)

    async def _pump_events(self, stdout: asyncio.StreamReader) -> None:
        """Keep transparent gateway denials in the Host-owned invocation ledger."""

        try:
            while True:
                line = await stdout.readline()
                if not line:
                    return
                try:
                    event = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    logger.warning(
                        "[network.gateway] discarded malformed event; "
                        f"runtime_identity={self._runtime_identity!r}"
                    )
                    continue
                if not isinstance(event, dict) or event.get("event") != "denied":
                    continue
                try:
                    denial = NetworkEgressDenialEvent.model_validate(event)
                except ValidationError:
                    logger.warning("[network.gateway] discarded malformed denial event")
                    continue
                self._ledger.record(
                    NetworkEgressDenied(
                        "transparent Task gateway denied the endpoint",
                        refusal=denial.refusal,
                    )
                )

        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError) as error:
            logger.debug(
                "[network.gateway] event pump stopped; "
                f"runtime_identity={self._runtime_identity!r} reason={error}"
            )

    def _gateway_process_environment(self) -> dict[str, str]:
        """The environment the gateway process runs its Task-local owner in.

        The Host's own trust anchors are removed before the Task's are written,
        because a connection opened for a Task is validated against what that
        Task declared and against nothing this machine happens to state. Every
        other name is inherited: the namespace's own configuration runs ``ip``
        and ``nft`` off this process's ``PATH``.
        """

        inherited = {
            name: value
            for name, value in os.environ.items()
            if name
            not in (
                OPENSSL_CERTIFICATE_FILE_ENV_NAME,
                OUTBOUND_TLS_DIRECTORY_ENV_NAME,
            )
        }
        return {**inherited, **self._task_network.trust_environment}

    async def aclose(self) -> None:
        self._task_network.withdraw(self._task_local_route)
        event_pump = self._event_pump_task
        self._event_pump_task = None
        if event_pump is not None:
            event_pump.cancel()
            await asyncio.gather(event_pump, return_exceptions=True)
        for descriptor in (
            self._network_namespace_fd,
            self._gateway_user_namespace_fd,
        ):
            if descriptor is not None:
                with suppress(OSError):
                    os.close(descriptor)
        self._network_namespace_fd = None
        self._gateway_user_namespace_fd = None
        process = self._process
        self._process = None
        if process is not None:
            await process.hard_kill(wait_timeout=5.0)
        await self._server.close()
        await self._host_loopback_server.close()
        with suppress(OSError):
            self._task_local_socket_path.unlink()
        with suppress(OSError):
            self.resolver_file.unlink()
        with suppress(OSError):
            self._resolver_root.rmdir()

    def _entry_user_namespace_fd(self) -> int:
        if self._user_namespace_fd != ABSENT_DESCRIPTOR:
            return self._user_namespace_fd
        descriptor = self._gateway_user_namespace_fd
        if descriptor is None:
            raise TaskNetworkGatewayUnavailable(
                "network_gateway.py:TaskNetworkGateway._entry_user_namespace_fd: "
                "the gateway has no user namespace to enter; "
                f"runtime_identity={self._runtime_identity!r}"
            )
        return descriptor

    def _require_network_namespace_fd(self) -> int:
        descriptor = self._network_namespace_fd
        if descriptor is None:
            raise TaskNetworkGatewayUnavailable(
                "network_gateway.py:TaskNetworkGateway._require_network_namespace_fd: "
                f"the gateway holds no network namespace; runtime_identity={self._runtime_identity!r}"
            )
        return descriptor

    async def _await_ready(self, process: ManagedProcess) -> int:
        stdout = process.stdout
        if stdout is None:
            raise TaskNetworkGatewayUnavailable(
                "network_gateway.py:TaskNetworkGateway._await_ready: the gateway "
                f"process has no output stream; runtime_identity={self._runtime_identity!r}"
            )
        try:
            # The gateway's exit closes this stream, so the wait ends on its
            # readiness or its exit; the backstop is only for a hung gateway.
            async with asyncio.timeout(LAUNCH_BACKSTOP_SECONDS):
                announced = await stdout.readline()
        except TimeoutError as timeout:
            raise TaskNetworkGatewayUnavailable(
                "network_gateway.py:TaskNetworkGateway._await_ready: the Task "
                "gateway neither reported readiness nor exited within the launch "
                f"backstop; pid={process.pid!r} awaited='readiness line' "
                f"backstop_seconds={LAUNCH_BACKSTOP_SECONDS!r} "
                f"runtime_identity={self._runtime_identity!r} "
                f"socket_path={str(self._socket_path)!r}"
            ) from timeout
        if not announced:
            raise TaskNetworkGatewayUnavailable(
                "network_gateway.py:TaskNetworkGateway._await_ready: this host "
                "cannot hold a transparent Task process gateway; "
                f"runtime_identity={self._runtime_identity!r} "
                f"reason={await _bounded_error(process)!r}"
            )
        event = json.loads(announced.decode("utf-8"))
        if event.get("event") != _READY_EVENT:
            raise TaskNetworkGatewayUnavailable(
                "network_gateway.py:TaskNetworkGateway._await_ready: the gateway "
                f"announced an unexpected event; runtime_identity={self._runtime_identity!r} "
                f"event={event!r}"
            )
        return int(event["gateway_port"])

    def _open_namespace_descriptors(self, process: ManagedProcess) -> None:
        pid = process.pid
        network_fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY)
        os.set_inheritable(network_fd, True)
        self._network_namespace_fd = network_fd
        if self._user_namespace_fd != ABSENT_DESCRIPTOR:
            return
        user_fd = os.open(f"/proc/{pid}/ns/user", os.O_RDONLY)
        os.set_inheritable(user_fd, True)
        self._gateway_user_namespace_fd = user_fd


async def _bounded_error(process: ManagedProcess) -> str:
    stderr = process.stderr
    if stderr is None:
        return ""
    try:
        async with asyncio.timeout(5.0):
            return (await stderr.read(4096)).decode("utf-8", errors="replace").strip()
    except TimeoutError:
        return ""


__all__ = [
    "TaskEgressDenialLedger",
    "TaskNetworkGateway",
    "TaskNetworkGatewayUnavailable",
]
