"""The transparent Task process gateway, executed inside its own namespace.

This module runs as ``python -m`` after ``task_namespace_entry`` has created the
Task's private network namespace, brought loopback up and routed every address
to it. It inherits the constructor-bound listeners and carries every authorized
stream to the Host authority over the existing Unix egress bridge. A TCP stream
to loopback is served from a socket listening in this namespace when there is
one and otherwise forwarded over a second Unix endpoint that dials only the
Host's loopback, after the Host authority admits it.

Because it executes inside the Task's network environment it is also the only
place a Host-side tool can reach that environment from, so it publishes a second
Unix endpoint the Host connects to. That direction carries no policy: what
arrives on it is already the Task's own environment.

It never terminates TLS, never creates a certificate authority and never reads
an application protocol to decide authorization. The only thing it decides is
which endpoint a connection was aimed at; whether that endpoint may be reached
is answered by ``TaskEgressAuthority`` on the other side of the bridge.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkDatagramSocket,
    NetworkDestinationRequirement,
    NetworkEgressPort,
)
from perdura.abi.execution.network_proxy import (
    StreamingProxyConnection,
    destination,
    pump,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenialEvent, NetworkEgressDenied
from perdura.infra.runtime.sandbox.network_egress import (
    LoopbackRouting,
    TaskLoopbackEgress,
    task_egress_environment,
)
from perdura.infra.runtime.sandbox.network_egress_transport import (
    UnixEgressClient,
    UnixEgressServer,
)
from perdura.infra.runtime.sandbox.task_listeners import listening
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    GATEWAY_ADDRESS,
    GATEWAY_DIAL_ADDRESS,
    IP_RECVORIGDSTADDR,
)

SO_ORIGINAL_DST = 80

# RFC 6598 shared address space. A synthetic answer must be redirected, so it
# cannot come from the loopback range the redirect deliberately excludes, and it
# must not be a real public address the Task could otherwise be told to trust.
_SYNTHETIC_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_SYNTHETIC_FIRST = int(_SYNTHETIC_NETWORK.network_address) + 1
_SYNTHETIC_LAST = int(_SYNTHETIC_NETWORK.broadcast_address) - 1

_DNS_QUERY_TYPE_A = 1
_DNS_QUERY_TYPE_AAAA = 28
_DNS_RESPONSE_FLAGS = 0x8180
_DNS_REFUSED_FLAGS = 0x8185
_DNS_ANSWER_TTL = 5
_DNS_MAX_LABEL_COUNT = 128
_SOCKS5_UNSPECIFIED_BIND = b"\x00\x00\x00\x00\x00\x00"
_SOCKS5_VERSION = 5
_SOCKS5_NO_AUTH = 0
_SOCKS5_CONNECT = 1
_SOCKS5_GRANTED = 0
_SOCKS5_NOT_ALLOWED = 2
_SOCKS5_ADDRESS_IPV4 = 1
_SOCKS5_ADDRESS_HOST = 3
_SOCKS5_ADDRESS_IPV6 = 4

_READY_EVENT = "ready"
_DENIED_EVENT = "denied"
_FAILED_EVENT = "failed"

# Every way one client's own bytes or socket can fail. They are foreign input,
# so they close that connection; the gateway keeps serving every other command.
_CLIENT_TRANSPORT_FAILURES = (
    OSError,
    ValueError,
    EOFError,
    UnicodeDecodeError,
    asyncio.LimitOverrunError,
)


class GatewayConfigurationError(RuntimeError):
    """The Task network namespace could not be given its redirect."""


@dataclass(frozen=True)
class _Origin:
    """One connection's original destination, before the redirect moved it."""

    host: str
    port: int
    redirected: bool


class _SyntheticNameMap:
    """The volatile address-to-name map one gateway answers from.

    The Host authorizes the name the Task asked for, not an address a later
    re-resolution produced, so the mapping is minted here and never leaves this
    process. It dies with the gateway, which is why no permission may be derived
    from an address alone.
    """

    def __init__(self) -> None:
        self._by_name: dict[str, str] = {}
        self._by_address: dict[str, str] = {}
        self._next = _SYNTHETIC_FIRST

    def address_for(self, name: str) -> str:
        existing = self._by_name.get(name)
        if existing is not None:
            return existing
        if self._next > _SYNTHETIC_LAST:
            raise GatewayConfigurationError(
                "network_gateway_server.py:_SyntheticNameMap.address_for: the "
                "synthetic address pool is exhausted; "
                f"pool={_SYNTHETIC_NETWORK!s} names={len(self._by_name)}"
            )
        address = str(ipaddress.IPv4Address(self._next))
        self._next += 1
        self._by_name[name] = address
        self._by_address[address] = name
        return address

    def name_for(self, address: str) -> str | None:
        return self._by_address.get(address)


def decode_dns_question(payload: bytes) -> tuple[str, int, int]:
    """Return the queried name, its type and the offset past the question."""

    if len(payload) < 12:
        raise ValueError(
            "network_gateway_server.py:decode_dns_question: a DNS query needs a "
            f"twelve byte header; size={len(payload)}"
        )
    offset = 12
    labels: list[str] = []
    while True:
        if offset >= len(payload):
            raise ValueError(
                "network_gateway_server.py:decode_dns_question: the question "
                f"name is truncated; offset={offset} size={len(payload)}"
            )
        length = payload[offset]
        if length == 0:
            offset += 1
            break
        if len(labels) >= _DNS_MAX_LABEL_COUNT:
            raise ValueError(
                "network_gateway_server.py:decode_dns_question: too many labels; "
                f"limit={_DNS_MAX_LABEL_COUNT}"
            )
        offset += 1
        labels.append(payload[offset : offset + length].decode("ascii", "replace"))
        offset += length
    if offset + 4 > len(payload):
        raise ValueError(
            "network_gateway_server.py:decode_dns_question: the question type is "
            f"truncated; offset={offset} size={len(payload)}"
        )
    query_type = struct.unpack_from("!H", payload, offset)[0]
    return ".".join(labels), query_type, offset + 4


def build_dns_answer(payload: bytes, *, address: str | None) -> bytes:
    """Answer one A query with a synthetic address, or answer nothing at all."""

    name, query_type, question_end = decode_dns_question(payload)
    del name
    question = payload[12:question_end]
    if query_type not in {_DNS_QUERY_TYPE_A, _DNS_QUERY_TYPE_AAAA}:
        header = payload[:2] + struct.pack("!HHHHH", _DNS_REFUSED_FLAGS, 1, 0, 0, 0)
        return header + question
    if query_type == _DNS_QUERY_TYPE_AAAA or address is None:
        header = payload[:2] + struct.pack("!HHHHH", _DNS_RESPONSE_FLAGS, 1, 0, 0, 0)
        return header + question
    header = payload[:2] + struct.pack("!HHHHH", _DNS_RESPONSE_FLAGS, 1, 1, 0, 0)
    answer = (
        b"\xc0\x0c"
        + struct.pack("!HHIH", _DNS_QUERY_TYPE_A, 1, _DNS_ANSWER_TTL, 4)
        + socket.inet_aton(address)
    )
    return header + question + answer


class _DnsStub(asyncio.DatagramProtocol):
    """The only resolver a Task namespace can reach."""

    def __init__(self, names: _SyntheticNameMap) -> None:
        self._names = names
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if not isinstance(transport, asyncio.DatagramTransport):
            raise TypeError(
                "network_gateway_server.py:_DnsStub.connection_made: expected a "
                f"datagram transport; actual_type={type(transport).__name__}"
            )
        self._transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str | int, ...]) -> None:
        transport = self._transport
        if transport is None:
            return
        try:
            name, query_type, _end = decode_dns_question(data)
        except ValueError:
            # Boundary normalization: a malformed query is answered with
            # nothing rather than crashing the only resolver the Task has.
            return
        address = (
            self._names.address_for(name) if query_type == _DNS_QUERY_TYPE_A else None
        )
        transport.sendto(build_dns_answer(data, address=address), addr)


@runtime_checkable
class AcceptedConnection(Protocol):
    """Whatever the accepted transport exposes as its socket.

    ``asyncio`` hands out a wrapper rather than a ``socket.socket``, and the one
    thing this gateway asks of it is the option the redirect recorded.
    """

    def getsockopt(self, level: int, optname: int, buflen: int) -> bytes: ...


def original_destination(connection: AcceptedConnection) -> tuple[str, int]:
    """Recover the address a redirected connection was actually aimed at."""

    raw = connection.getsockopt(socket.SOL_IP, SO_ORIGINAL_DST, 16)
    port = struct.unpack_from("!H", raw, 2)[0]
    return socket.inet_ntoa(raw[4:8]), port


def original_datagram_destination(
    ancillary: list[tuple[int, int, bytes]],
) -> tuple[str, int]:
    """Recover the endpoint attached to one redirected IPv4 datagram."""

    candidates = [
        payload
        for level, kind, payload in ancillary
        if level == socket.SOL_IP and kind == IP_RECVORIGDSTADDR
    ]
    if (
        len(candidates) != 1
        or len(candidates[0]) != 16
        or struct.unpack_from("=H", candidates[0])[0] != socket.AF_INET
    ):
        raise OSError(
            "network_gateway_server.py:original_datagram_destination: expected "
            "one IP_RECVORIGDSTADDR sockaddr; "
            f"candidate_count={len(candidates)} sizes="
            f"{tuple(len(item) for item in candidates)!r}"
        )
    raw = candidates[0]
    return socket.inet_ntoa(raw[4:8]), struct.unpack_from("!H", raw, 2)[0]


async def _receive_original_datagram(
    listener: socket.socket,
) -> tuple[bytes, tuple[str, int], tuple[str, int]]:
    loop = asyncio.get_running_loop()
    ready = loop.create_future()

    def receive() -> None:
        try:
            data, ancillary, flags, source = listener.recvmsg(65535, 1024)
            if flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
                raise OSError(
                    "gateway received a truncated datagram or ancillary endpoint"
                )
        except BlockingIOError:
            return
        except BaseException as error:
            loop.remove_reader(listener.fileno())
            ready.set_exception(error)
            return
        loop.remove_reader(listener.fileno())
        ready.set_result((data, ancillary, source))

    loop.add_reader(listener.fileno(), receive)
    try:
        data, ancillary, source = await ready
    finally:
        loop.remove_reader(listener.fileno())
    source_host, source_port = source[:2]
    return (
        data,
        (str(source_host), int(source_port)),
        original_datagram_destination(ancillary),
    )


def _reset_connection(writer: asyncio.StreamWriter) -> None:
    """Close a connection the gateway could not carry with a reset.

    The redirect accepts before the gateway knows whether anything is
    listening, so a destination nothing listens on is told to the client as a
    reset rather than as a clean end of stream.
    """

    connection = writer.get_extra_info("socket")
    if connection is None:
        return
    try:
        connection.setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
        )
    except OSError:
        # The client is already gone; there is nothing left to reset.
        return


def _emit(event: str, **fields: object) -> None:
    sys.stdout.write(json.dumps({"event": event, **fields}, separators=(",", ":")))
    sys.stdout.write("\n")
    sys.stdout.flush()


class TaskProcessGateway:
    """One Shell session's gateway: the only route out of its namespace."""

    def __init__(
        self,
        *,
        egress_socket_path: Path,
        host_loopback_socket_path: Path,
        task_local_socket_path: Path,
        tcp_listener: socket.socket,
        udp_listener: socket.socket,
        dns_listener: socket.socket,
    ) -> None:
        self._egress = UnixEgressClient(
            socket_path=egress_socket_path,
            policy=DEFAULT_NETWORK_STREAM_POLICY,
        )
        self._host_loopback = UnixEgressClient(
            socket_path=host_loopback_socket_path,
            policy=DEFAULT_NETWORK_STREAM_POLICY,
        )
        # This process runs inside the Task's own network environment, so its
        # own loopback is that environment. The anchors come from the process
        # environment the Host composed for this Task; the Host's own are never
        # read, because that environment is nobody's Task declaration.
        self._task_local = TaskLoopbackEgress(
            environment=task_egress_environment(os.environ),
            policy=DEFAULT_NETWORK_STREAM_POLICY,
            source_address=GATEWAY_DIAL_ADDRESS,
        )
        # A loopback destination is the Task's own listener when one exists and
        # the Host's loopback otherwise; the Host admits the second.
        self._loopback = LoopbackRouting(
            task=self._task_local,
            host=self._host_loopback,
            listening=listening,
        )
        self._task_local_server = UnixEgressServer(
            path=task_local_socket_path,
            authority=self._task_local,
            listening=listening,
        )
        self._names = _SyntheticNameMap()
        self._proxy_connection = StreamingProxyConnection(
            resolve_egress=self._egress_for,
            report_denial=self._report_denial,
        )
        self._listener = tcp_listener
        self._port = int(tcp_listener.getsockname()[1])
        self._udp_listener = udp_listener
        self._udp_listener.setblocking(False)
        self._dns_listener = dns_listener
        self._dns_listener.setblocking(False)
        self._udp_responses: dict[tuple[str, int], socket.socket] = {}
        self._udp_flows: dict[
            tuple[tuple[str, int], str, int],
            tuple[asyncio.Queue[bytes], asyncio.Task[None]],
        ] = {}

    @property
    def port(self) -> int:
        return self._port

    def _egress_for(
        self, destination: NetworkDestinationRequirement
    ) -> NetworkEgressPort:
        """Whose owner carries this destination out of, or inside, the Task.

        A loopback destination is served by a listener in this namespace when
        there is one and by the Host's loopback otherwise; every other
        destination is the Host authority's.
        """

        if destination.names_task_network_environment:
            return self._loopback
        return self._egress

    async def serve(self) -> None:
        loop = asyncio.get_running_loop()
        dns_transport, _protocol = await loop.create_datagram_endpoint(
            lambda: _DnsStub(self._names),
            sock=self._dns_listener,
        )
        await self._task_local_server.start()
        server = await asyncio.start_server(self._accept, sock=self._listener)
        _emit(_READY_EVENT, gateway_port=self._port)
        try:
            async with server:
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(server.serve_forever())
                    tasks.create_task(self._serve_udp(tasks))
        finally:
            dns_transport.close()
            self._udp_listener.close()
            flows = tuple(task for _queue, task in self._udp_flows.values())
            for task in flows:
                task.cancel()
            await asyncio.gather(*flows, return_exceptions=True)
            for response in self._udp_responses.values():
                response.close()
            self._udp_responses.clear()
            await self._task_local_server.close()

    async def _serve_udp(self, tasks: asyncio.TaskGroup) -> None:
        while True:
            payload, source, target = await _receive_original_datagram(
                self._udp_listener
            )
            address, port = target
            host = self._names.name_for(address) or address
            key = (source, host, port)
            existing = self._udp_flows.get(key)
            if existing is None or existing[1].done():
                queue: asyncio.Queue[bytes] = asyncio.Queue(
                    maxsize=DEFAULT_NETWORK_STREAM_POLICY.queue_depth
                )
                task = tasks.create_task(
                    self._carry_udp_flow(
                        source=source,
                        host=host,
                        port=port,
                        original=target,
                        request_queue=queue,
                    )
                )
                self._udp_flows[key] = (queue, task)
                task.add_done_callback(
                    lambda completed, flow_key=key: self._forget_udp_flow(
                        flow_key, completed
                    )
                )
                existing = (queue, task)
            await existing[0].put(payload)

    def _forget_udp_flow(
        self, key: tuple[tuple[str, int], str, int], task: asyncio.Task[None]
    ) -> None:
        current = self._udp_flows.get(key)
        if current is not None and current[1] is task:
            self._udp_flows.pop(key)

    async def _carry_udp_flow(
        self,
        *,
        source: tuple[str, int],
        host: str,
        port: int,
        original: tuple[str, int],
        request_queue: asyncio.Queue[bytes],
    ) -> None:
        try:
            requested = destination(host, port)
            egress = self._egress_for(requested)
            async with egress.open_udp(requested) as upstream:
                try:
                    async with asyncio.TaskGroup() as tasks:
                        tasks.create_task(
                            self._send_udp_requests(request_queue, upstream)
                        )
                        tasks.create_task(
                            self._receive_udp_responses(source, original, upstream)
                        )
                except* _CLIENT_TRANSPORT_FAILURES as failures:
                    _emit(_FAILED_EVENT, reason=str(failures))
        except NetworkEgressDenied as denied:
            self._report_denial(f"{host}:{port}", denied)
        except _CLIENT_TRANSPORT_FAILURES as error:
            _emit(_FAILED_EVENT, reason=f"{type(error).__name__}: {error}")

    async def _send_udp_requests(
        self,
        request_queue: asyncio.Queue[bytes],
        upstream: NetworkDatagramSocket,
    ) -> None:
        while True:
            await upstream.send(await request_queue.get())

    async def _receive_udp_responses(
        self,
        source: tuple[str, int],
        original: tuple[str, int],
        upstream: NetworkDatagramSocket,
    ) -> None:
        loop = asyncio.get_running_loop()
        response = self._udp_responses.get(original)
        if response is None:
            response = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                response.setblocking(False)
                response.bind(original)
            except BaseException:
                response.close()
                raise
            self._udp_responses[original] = response
        while True:
            await loop.sock_sendto(
                response,
                await upstream.receive(),
                source,
            )

    async def _accept(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            await self._carry(reader, writer)
        except _CLIENT_TRANSPORT_FAILURES as error:
            # Boundary normalization: one client's transport failure closes that
            # client, never the gateway every other command depends on.
            _emit(_FAILED_EVENT, reason=f"{type(error).__name__}: {error}")
            _reset_connection(writer)
        finally:
            writer.close()

    async def _carry(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        connection = writer.get_extra_info("socket")
        if not isinstance(connection, AcceptedConnection):
            raise OSError(
                "network_gateway_server.py:TaskProcessGateway._carry: the "
                "accepted connection exposes no socket; "
                f"value_type={type(connection).__name__}"
            )
        origin = self._resolve_origin(connection)
        if origin.redirected:
            await self._carry_transparent(reader, writer, origin)
            return
        first = await reader.read(1)
        if not first:
            return
        if first[0] == _SOCKS5_VERSION:
            await self._carry_socks5(reader, writer)
            return
        await self._proxy_connection.carry_with_first(reader, writer, first)

    def _resolve_origin(self, connection: AcceptedConnection) -> _Origin:
        address, port = original_destination(connection)
        if address == GATEWAY_ADDRESS and port == self._port:
            return _Origin(host=address, port=port, redirected=False)
        return _Origin(
            host=self._names.name_for(address) or address,
            port=port,
            redirected=True,
        )

    async def _carry_transparent(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        origin: _Origin,
    ) -> None:
        try:
            requested = destination(origin.host, origin.port)
            egress = self._egress_for(requested)
            async with egress.open_tcp(requested) as upstream:
                await pump(reader, writer, upstream)
        except NetworkEgressDenied as denied:
            self._report_denial(f"{origin.host}:{origin.port}", denied)

    async def _carry_socks5(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        method_count = (await reader.readexactly(1))[0]
        await reader.readexactly(method_count)
        writer.write(bytes((_SOCKS5_VERSION, _SOCKS5_NO_AUTH)))
        await writer.drain()
        header = await reader.readexactly(4)
        if header[1] != _SOCKS5_CONNECT:
            raise ValueError(
                "network_gateway_server.py:TaskProcessGateway._carry_socks5: only "
                f"CONNECT is carried; command={header[1]}"
            )
        host, port = await _read_socks5_address(reader, header[3])
        granted = False
        try:
            requested = destination(host, port)
            egress = self._egress_for(requested)
            async with egress.open_tcp(requested) as upstream:
                writer.write(
                    bytes((_SOCKS5_VERSION, _SOCKS5_GRANTED, 0, _SOCKS5_ADDRESS_IPV4))
                    + _SOCKS5_UNSPECIFIED_BIND
                )
                granted = True
                await writer.drain()
                await pump(reader, writer, upstream)
        except NetworkEgressDenied as denied:
            if not granted:
                writer.write(
                    bytes(
                        (_SOCKS5_VERSION, _SOCKS5_NOT_ALLOWED, 0, _SOCKS5_ADDRESS_IPV4)
                    )
                    + _SOCKS5_UNSPECIFIED_BIND
                )
                await writer.drain()
            self._report_denial(f"{host}:{port}", denied)

    def _report_denial(self, endpoint: str, denied: NetworkEgressDenied) -> None:
        event = NetworkEgressDenialEvent(endpoint=endpoint, refusal=denied.refusal)
        _emit(_DENIED_EVENT, **event.model_dump(mode="json", exclude={"event"}))


async def _read_socks5_address(
    reader: asyncio.StreamReader,
    address_type: int,
) -> tuple[str, int]:
    if address_type == _SOCKS5_ADDRESS_IPV4:
        host = socket.inet_ntoa(await reader.readexactly(4))
    elif address_type == _SOCKS5_ADDRESS_IPV6:
        host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
    elif address_type == _SOCKS5_ADDRESS_HOST:
        length = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(length)).decode("idna")
    else:
        raise ValueError(
            "network_gateway_server.py:_read_socks5_address: unknown address "
            f"type; address_type={address_type}"
        )
    port = struct.unpack("!H", await reader.readexactly(2))[0]
    return host, port


async def _serve_until_host_ends(gateway: TaskProcessGateway) -> None:
    """Serve while the inherited standard input is open.

    The Host writes nothing there. It closes with the Host, also when the Host
    and its process broker are killed and nothing is left to end this process.
    Returning ends the loop, which cancels every connection still carried.
    """

    host = asyncio.StreamReader()
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(host), sys.stdin.buffer
    )
    host_ended = asyncio.create_task(host.read())
    serving = asyncio.create_task(gateway.serve())
    try:
        await asyncio.wait((host_ended, serving), return_when=asyncio.FIRST_COMPLETED)
        if serving.done():
            await serving
    finally:
        transport.close()


def main(arguments: list[str]) -> int:
    if len(arguments) != 6:
        raise ValueError(
            "network_gateway_server.py:main: expected the Host egress socket "
            "path, the Host loopback socket path and the Task-local socket "
            "path this gateway publishes, then three listener descriptors; "
            f"expected=6 arguments actual={len(arguments)} arguments={arguments!r}"
        )
    gateway = TaskProcessGateway(
        egress_socket_path=Path(arguments[0]),
        host_loopback_socket_path=Path(arguments[1]),
        task_local_socket_path=Path(arguments[2]),
        tcp_listener=socket.socket(fileno=int(arguments[3])),
        udp_listener=socket.socket(fileno=int(arguments[4])),
        dns_listener=socket.socket(fileno=int(arguments[5])),
    )
    asyncio.run(_serve_until_host_ends(gateway))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
