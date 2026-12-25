"""The two owners of this Host's outbound connections, and their shared transport.

Which owner a path belongs to is decided by one question: whether a Task can
construct the destination. An Agent-named destination is a Task policy decision
and belongs to :class:`TaskEgressAuthority`; a destination an operator closed in
configuration leaves no decision for a permission to carry and belongs to
:class:`HostConfiguredEgress`.

Both owners are live transports over ``httpx`` and ``anyio``, so both live here
with the runtime. A plugin never imports either: it receives the one endpoint it
was configured for through :class:`HostConfiguredEgressFactory`, which
:func:`host_configured_egress` implements and the composition root binds.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from copy import copy
from dataclasses import dataclass
from functools import cached_property, partial
from types import MappingProxyType
from typing import Protocol

import anyio
import httpx
from anyio.abc import ConnectedUDPSocket, SocketStream
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkByteStream,
    NetworkDatagramSocket,
    NetworkDestinationRequirement,
    NetworkEgressPort,
    NetworkHeaders,
    NetworkHttpAccess,
    NetworkHttpExchange,
    NetworkHttpRequestHead,
    NetworkHttpResponseHead,
    NetworkHttpTimeoutCaps,
    NetworkStreamPolicy,
    TaskEgressUpstreamProxy,
    TaskSessionControlledEgressRoute,
    TaskSessionNetworkRoutes,
)
from perdura.abi.execution.process_environment import (
    OPENSSL_CERTIFICATE_FILE_ENV_NAME,
    OUTBOUND_TLS_DIRECTORY_ENV_NAME,
    require_valid_trust_inputs,
)
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    HostConfiguredEgressPort,
    NetworkEgressDenied,
    http_destination,
)
from perdura.abi.plugin.network_permission import (
    HeldEndpointAdmissionPort,
    HeldEndpoints,
    NetworkPermissionAdmission,
    OngoingOperationAdmissionPort,
    ResourceNetworkAdmissionPort,
    network_endpoint_requirement,
    refuse_unaddressable_destination,
)
from perdura.abi.plugin.permission import (
    NetworkNamespace,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.permission_refusal import permission_refusal
from perdura.infra.runtime.sandbox.upstream_proxy import (
    HTTPProxyTransport,
    connect_tcp_via_proxy,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import InstanceId

_NO_DECLARED_TRUST_ANCHORS: Mapping[str, str] = MappingProxyType({})


def literal_endpoint(destination: NetworkDestinationRequirement) -> str:
    """``host:port`` exactly as it was written, never folded to a Task reading.

    The sole authority for naming an endpoint by its literal: an owner that
    dials the literal reports the literal, so no message shows a host the
    connection will not use.
    """

    port = "*" if destination.port is None else str(destination.port)
    return f"{destination.host}:{port}"


def required_port(
    destination: NetworkDestinationRequirement,
    *,
    location: str,
) -> int:
    """The concrete port a live connection needs, or a refusal naming the ask."""

    port = destination.port
    if port is None:
        raise ValueError(
            f"{location}: a live connection needs a concrete port; "
            f"destination={destination.matcher_candidate!r}"
        )
    return port


@dataclass(frozen=True)
class EgressEnvironment:
    """Whose environment one egress owner opens its connections in.

    The two owners answer this differently and neither reads the other's.
    ``trust`` is the verification context the TLS handshake is validated
    against; ``honours_host_process_environment`` decides whether the client
    stack consults the Host process for a proxy. They travel together because
    an owner's proxy and its trust anchors are one environment, and splitting
    them would let a connection be validated against one machine's
    configuration while being routed by another's.

    ``trust`` is built by ``build_trust`` when a connection first asks for it
    and is then this owner's own context; an owner that opens no TLS
    connection never loads a certificate bundle.
    """

    build_trust: Callable[[], ssl.SSLContext]
    honours_host_process_environment: bool

    @cached_property
    def trust(self) -> ssl.SSLContext:
        return self.build_trust()


def host_process_egress_environment() -> EgressEnvironment:
    """The environment an operator-configured connection is opened in.

    The Host network environment matches the machine, so this owner honours the
    Host's own proxy and trust configuration: an operator behind a proxy or a
    TLS-inspecting gateway keeps working, and there is no Perdura-specific way to
    re-declare what the Host already states. Each call builds its own context,
    because a context is mutable and an owner's trust is not shared with
    another owner.
    """

    return EgressEnvironment(
        build_trust=partial(httpx.create_ssl_context, verify=True, trust_env=True),
        honours_host_process_environment=True,
    )


def _source_for(address: str, source_address: str | None) -> str | None:
    """The local address a connection to ``address`` binds, if any.

    A source address is an IPv4 literal, so it applies to an IPv4 target only;
    an IPv6 target is connected from whatever address the stack picks.
    """

    if source_address is None:
        return None
    try:
        target = ipaddress.ip_address(address)
    except ValueError:
        return None
    return source_address if target.version == 4 else None


def _pinned_attempts(addresses: tuple[str, ...]) -> Iterator[tuple[str, bool]]:
    """Each pinned address, with whether another one remains after it."""

    for index, address in enumerate(addresses):
        yield address, index + 1 < len(addresses)


_CONTENT_ENCODING_HEADER = "content-encoding"
_CONTENT_LENGTH_HEADER = "content-length"
_TRANSFER_ENCODING_HEADER = "transfer-encoding"
_CONNECTION_HEADER = "connection"


def streamed_response_headers(response: httpx.Response) -> NetworkHeaders:
    """Describe the decoded block stream rather than the origin's wire framing.

    Invariant: an exchange body is always content-decoded and re-framed by this
    transport, so a forwarded wire encoding would make the next client decode
    or dechunk a second time, and a compressed ``content-length`` would
    contradict the block stream.
    """

    encoded = bool(response.headers.get_list(_CONTENT_ENCODING_HEADER))
    dropped = {
        _CONTENT_ENCODING_HEADER,
        _TRANSFER_ENCODING_HEADER,
        _CONNECTION_HEADER,
    }
    if encoded:
        dropped.add(_CONTENT_LENGTH_HEADER)
    return tuple(
        (name, value)
        for name, value in response.headers.multi_items()
        if name.lower() not in dropped
    )


class UpstreamByteStream(NetworkByteStream):
    """Backpressured adapter over one live upstream socket."""

    def __init__(
        self,
        stream: SocketStream,
        *,
        policy: NetworkStreamPolicy,
    ) -> None:
        self._stream = stream
        self._policy = policy

    async def send(self, data: bytes) -> None:
        if len(data) > self._policy.block_bytes:
            raise ValueError(
                "network_egress.py:UpstreamByteStream.send: one block exceeds "
                f"the transport block size; block_bytes={self._policy.block_bytes} "
                f"actual={len(data)}"
            )
        with anyio.fail_after(self._policy.idle_timeout_seconds):
            await self._stream.send(data)

    async def receive(self) -> bytes:
        with anyio.fail_after(self._policy.idle_timeout_seconds):
            try:
                return await self._stream.receive(self._policy.block_bytes)
            except anyio.EndOfStream:
                # Boundary normalization: the contract's one end-of-stream value.
                return b""

    async def send_eof(self) -> None:
        await self._stream.send_eof()

    async def aclose(self) -> None:
        await self._stream.aclose()


class UpstreamDatagramSocket(NetworkDatagramSocket):
    """Backpressured adapter over one connected upstream UDP socket."""

    def __init__(
        self,
        socket: ConnectedUDPSocket,
        *,
        policy: NetworkStreamPolicy,
    ) -> None:
        self._socket = socket
        self._policy = policy

    async def send(self, data: bytes) -> None:
        if len(data) > self._policy.block_bytes:
            raise ValueError(
                "network_egress.py:UpstreamDatagramSocket.send: one datagram "
                "exceeds the transport block size; "
                f"block_bytes={self._policy.block_bytes} actual={len(data)}"
            )
        with anyio.fail_after(self._policy.idle_timeout_seconds):
            await self._socket.send(data)

    async def receive(self) -> bytes:
        with anyio.fail_after(self._policy.idle_timeout_seconds):
            return await self._socket.receive()

    async def aclose(self) -> None:
        await self._socket.aclose()


def _pinned_request_headers(
    head: NetworkHttpRequestHead,
    original: httpx.URL,
) -> list[tuple[str, str]]:
    """The request headers, carrying the name the origin is asked for.

    The connection dials an address, so the authority the URL named would
    otherwise be lost: a client stack derives ``Host`` from the URL it is given.
    A caller that already stated one keeps it.
    """

    headers = list(head.headers)
    if head.header_values("host"):
        return headers
    return [*headers, ("host", original.netloc.decode("ascii"))]


_BODY_FRAMING_HEADERS = ("content-length", "transfer-encoding")


async def _resume_body(
    first: bytes,
    remaining: AsyncIterator[bytes],
) -> AsyncIterator[bytes]:
    yield first
    async for block in remaining:
        yield block


async def _framed_request_body(
    head: NetworkHttpRequestHead,
    body: AsyncIterator[bytes],
) -> AsyncIterator[bytes] | None:
    """The body the upstream request carries, or ``None`` when it has none.

    The sole authority for how an upstream request is framed, on every route.
    A head that declares its framing keeps it, so the body goes out exactly as
    its caller framed it. A head that declares none has a body only if its
    stream yields a byte: handing the client stack an exhausted stream would
    make it declare a chunked body on a request that never had one.
    """

    if any(head.header_values(name) for name in _BODY_FRAMING_HEADERS):
        return body
    async for block in body:
        if block:
            return _resume_body(block, body)
    return None


async def _send_to_pinned_address(
    client: httpx.AsyncClient,
    head: NetworkHttpRequestHead,
    body: AsyncIterator[bytes] | None,
    *,
    original: httpx.URL,
    addresses: tuple[str, ...],
) -> httpx.Response:
    """Open the exchange on the first pinned address that accepts a connection.

    Every address here came out of one resolution of the endpoint its owner
    admitted, so moving to the next one after a refused connection stays inside
    the set that was authorized while keeping the reachability a resolver-driven
    connect already had. The name still travels in ``Host`` and in the TLS
    server name, so the certificate is verified against the name and not
    against the address this connection happens to use.
    """

    headers = _pinned_request_headers(head, original)
    server_name = original.raw_host.decode("ascii")
    for address, another_remains in _pinned_attempts(addresses):
        request = client.build_request(
            head.method,
            original.copy_with(host=address),
            headers=headers,
            content=body,
            extensions={"sni_hostname": server_name},
        )
        try:
            return await client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Boundary normalization: an address that never accepted the
            # connection is not the endpoint's answer while another resolved
            # address remains.
            if not another_remains:
                raise
    raise OSError(
        "network_egress.py:_send_to_pinned_address: an admitted endpoint "
        f"carries no address to connect to; url={head.url!r} "
        f"addresses={addresses!r}"
    )


@asynccontextmanager
async def stream_http(
    head: NetworkHttpRequestHead,
    body: AsyncIterator[bytes],
    *,
    policy: NetworkStreamPolicy,
    environment: EgressEnvironment,
    addresses: tuple[str, ...],
    proxy: TaskEgressUpstreamProxy | None = None,
    source_address: str | None = None,
) -> AsyncIterator[NetworkHttpExchange]:
    """Carry one already-admitted HTTP exchange, framed by ``policy``.

    ``addresses`` carries pinned addresses or a proxy-resolved name, and
    ``environment`` supplies its proxy policy and trust anchors. Both belong
    to the owner that admitted
    the endpoint, so target resolution follows the admitted route and no
    connection is opened in an environment nobody here owns.

    Redirects are never followed here: a new location is a new endpoint and
    re-enters its owner's admission instead of being resolved below it.
    """

    original = httpx.URL(head.url)
    timeouts = NetworkHttpTimeoutCaps(
        connect=min(
            policy.connect_timeout_seconds,
            head.timeouts.connect or policy.connect_timeout_seconds,
        ),
        read=min(
            policy.idle_timeout_seconds,
            head.timeouts.read or policy.idle_timeout_seconds,
        ),
        write=min(
            policy.idle_timeout_seconds,
            head.timeouts.write or policy.idle_timeout_seconds,
        ),
        pool=min(
            policy.connect_timeout_seconds,
            head.timeouts.pool or policy.connect_timeout_seconds,
        ),
    )
    timeout = httpx.Timeout(
        connect=timeouts.connect,
        read=timeouts.read,
        write=timeouts.write,
        pool=timeouts.pool,
    )
    transport = (
        None
        if proxy is None
        else HTTPProxyTransport(
            original=original,
            addresses=addresses,
            proxy=proxy,
            trust=environment.trust,
            policy=policy,
            timeouts=timeouts,
        )
    )
    if transport is None and source_address is not None:
        transport = httpx.AsyncHTTPTransport(
            verify=environment.trust,
            trust_env=environment.honours_host_process_environment,
            local_address=source_address,
        )
    async with httpx.AsyncClient(
        follow_redirects=False,
        trust_env=environment.honours_host_process_environment,
        verify=environment.trust,
        transport=transport,
        timeout=timeout,
    ) as client:
        framed_body = await _framed_request_body(head, body)
        if proxy is None:
            response = await _send_to_pinned_address(
                client,
                head,
                framed_body,
                original=original,
                addresses=addresses,
            )
        else:
            response = await client.send(
                client.build_request(
                    head.method,
                    original,
                    headers=_pinned_request_headers(head, original),
                    content=framed_body,
                ),
                stream=True,
            )
        # Blocks are the transport's own reads, never an accumulation to
        # ``block_bytes``: waiting for a full block would hold back an event
        # stream until the next 16 MiB arrived.
        try:
            yield NetworkHttpExchange(
                head=NetworkHttpResponseHead(
                    status_code=response.status_code,
                    headers=streamed_response_headers(response),
                    url=str(original),
                ),
                body=response.aiter_bytes(),
            )
        finally:
            await response.aclose()


async def _connect_to_pinned_address(
    addresses: tuple[str, ...],
    port: int,
    *,
    policy: NetworkStreamPolicy,
    source_address: str | None = None,
) -> SocketStream:
    """Connect to the first pinned address that accepts, for the same reason."""

    for address, another_remains in _pinned_attempts(addresses):
        try:
            with anyio.fail_after(policy.connect_timeout_seconds):
                return await anyio.connect_tcp(
                    address,
                    port,
                    local_host=_source_for(address, source_address),
                )
        except OSError:
            # Boundary normalization: see `_send_to_pinned_address`.
            if not another_remains:
                raise
    raise OSError(
        "network_egress.py:_connect_to_pinned_address: an admitted endpoint "
        f"carries no address to connect to; port={port} addresses={addresses!r}"
    )


@asynccontextmanager
async def connect_tcp(
    addresses: tuple[str, ...],
    port: int,
    *,
    policy: NetworkStreamPolicy,
    proxy: TaskEgressUpstreamProxy | None = None,
    source_address: str | None = None,
) -> AsyncIterator[NetworkByteStream]:
    """Carry one already-admitted TCP stream, framed by ``policy``.

    ``source_address`` is the local IPv4 address the connection is made from;
    it applies to IPv4 targets only.
    """

    if proxy is None:
        stream = await _connect_to_pinned_address(
            addresses, port, policy=policy, source_address=source_address
        )
    else:
        stream = await connect_tcp_via_proxy(
            addresses,
            port,
            proxy=proxy,
            policy=policy,
        )
    upstream = UpstreamByteStream(stream, policy=policy)
    try:
        yield upstream
    finally:
        await upstream.aclose()


@asynccontextmanager
async def connect_udp(
    addresses: tuple[str, ...],
    port: int,
    *,
    policy: NetworkStreamPolicy,
) -> AsyncIterator[NetworkDatagramSocket]:
    """Carry one already-admitted connected UDP flow, framed by ``policy``."""

    if not addresses:
        raise OSError(
            "network_egress.py:connect_udp: resolution returned no addresses; "
            f"port={port}"
        )
    with anyio.fail_after(policy.connect_timeout_seconds):
        socket = await anyio.create_connected_udp_socket(
            remote_host=addresses[0], remote_port=port
        )
    upstream = UpstreamDatagramSocket(socket, policy=policy)
    try:
        yield upstream
    finally:
        await upstream.aclose()


def _packaged_public_trust() -> ssl.SSLContext:
    """The verification context a Task presents when it declares none.

    ``trust_env=False`` is the whole point: the Host process environment is one
    operator's configuration of this machine and is nobody's Task declaration,
    so it never decides what a connection opened for a Task validates against.
    Each call builds its own context, because a context is mutable and one
    Task's trust is not shared with another Task's.
    """

    return httpx.create_ssl_context(verify=True, trust_env=False)


def task_egress_environment(environment: Mapping[str, str]) -> EgressEnvironment:
    """The one environment a Task's own egress opens its connections in.

    ``environment`` is the Task's composed process environment — the startup
    Host snapshot, the Job ``.env`` and the Task ``.env`` — so a trust anchor
    reaches this connection exactly when it reaches a Shell child, and a
    per-invocation environment stays an override for one command. Only the two
    OpenSSL spellings are read here: the remaining outbound TLS names are the
    vocabularies of requests, curl, rustls, node and git, which continue to
    reach the child processes that understand them.

    The Host process environment is never consulted, in either direction: it is
    one operator's configuration of this machine and is nobody's Task
    declaration, so it decides neither what this connection validates against
    nor which proxy it is routed through. Where a Task declares nothing, the
    packaged public bundle stands.

    Invalid input fails here rather than at the first handshake, against the
    same validation a spawn already performs.
    """

    require_valid_trust_inputs(environment)
    certificate_file = environment.get(OPENSSL_CERTIFICATE_FILE_ENV_NAME, "").strip()
    certificate_directory = environment.get(OUTBOUND_TLS_DIRECTORY_ENV_NAME, "").strip()
    if not certificate_file and not certificate_directory:
        return EgressEnvironment(
            build_trust=_packaged_public_trust,
            honours_host_process_environment=False,
        )
    declared = ssl.create_default_context(
        cafile=certificate_file or None,
        capath=certificate_directory or None,
    )
    return EgressEnvironment(
        build_trust=lambda: declared,
        honours_host_process_environment=False,
    )


_TASK_LOCAL_LOOPBACK_ADDRESSES = ("127.0.0.1", "::1")


def task_local_addresses(destination: NetworkDestinationRequirement) -> tuple[str, ...]:
    """Where a Task's own network environment answers for one destination.

    An address literal is connected to as written, because it already names one
    of the loopback addresses. A name is connected to on both families, in that
    order, because a Task binds one of them and every spelling of the Task's own
    environment is one identity.
    """

    try:
        ipaddress.ip_address(destination.host)
    except ValueError:
        return _TASK_LOCAL_LOOPBACK_ADDRESSES
    return (destination.host,)


class TaskLoopbackEgress(NetworkEgressPort):
    """Serve the Task's own network environment from inside that environment.

    No permission is evaluated and no denial is recorded: a Task's traffic
    inside its own network environment is not a policy event, so this owner has
    no permission input at all. The one thing it refuses is a destination that
    is not the Task's own environment, because it holds no route to anything
    else and leaving is :class:`TaskEgressAuthority`'s decision.

    Where it runs is what makes it the Task's: on a platform that isolates the
    Task network environment this executes inside that environment and the Host
    reaches it over the Task's own bridge; on a platform that does not, the Task
    and the Host share one loopback and this executes in the Host process.
    """

    def __init__(
        self,
        *,
        environment: EgressEnvironment,
        policy: NetworkStreamPolicy = DEFAULT_NETWORK_STREAM_POLICY,
        source_address: str | None = None,
    ) -> None:
        self._environment = environment
        self._policy = policy
        self._source_address = source_address

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._policy

    def _require_task_local(
        self,
        destination: NetworkDestinationRequirement,
    ) -> None:
        if destination.names_task_network_environment:
            return
        raise NetworkEgressDenied(
            "network_egress.py:TaskLoopbackEgress._require_task_local: this "
            "owner carries only the Task's own network environment; "
            f"expected=a task-local destination "
            f"requested={destination.matcher_candidate!r}"
        )

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        destination = http_destination(head.url)
        self._require_task_local(destination)
        async with stream_http(
            head,
            body,
            policy=self._policy,
            environment=self._environment,
            addresses=task_local_addresses(destination),
            source_address=self._source_address,
        ) as exchange:
            yield exchange

    @asynccontextmanager
    async def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkByteStream]:
        self._require_task_local(destination)
        port = required_port(
            destination,
            location="network_egress.py:TaskLoopbackEgress.open_tcp",
        )
        async with connect_tcp(
            task_local_addresses(destination),
            port,
            policy=self._policy,
            source_address=self._source_address,
        ) as stream:
            yield stream

    @asynccontextmanager
    async def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkDatagramSocket]:
        self._require_task_local(destination)
        port = required_port(
            destination,
            location="network_egress.py:TaskLoopbackEgress.open_udp",
        )
        async with connect_udp(
            task_local_addresses(destination),
            port,
            policy=self._policy,
        ) as datagrams:
            yield datagrams


TaskListening = Callable[[NetworkDestinationRequirement], Awaitable[bool]]
"""Whether a socket listens in the Task's own network namespace for a destination."""


class LoopbackRouting(NetworkEgressPort):
    """Choose, per loopback destination, the Task's own listener or the Host's.

    A destination is served by ``task`` when a socket is listening for it in the
    Task's own network namespace and by ``host`` otherwise. Which one is decided
    by reading the listening table, never by connecting, so a one-shot Task
    server is not consumed and a request body is never consumed by an attempt
    that is then repeated. A datagram has no listener to read and stays in the
    Task's namespace.
    """

    def __init__(
        self,
        *,
        task: NetworkEgressPort,
        host: NetworkEgressPort,
        listening: TaskListening,
    ) -> None:
        self._task = task
        self._host = host
        self._listening = listening

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._task.policy

    async def _chosen(
        self, destination: NetworkDestinationRequirement
    ) -> NetworkEgressPort:
        return self._task if await self._listening(destination) else self._host

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        chosen = await self._chosen(http_destination(head.url))
        async with chosen.open_http(head, body) as exchange:
            yield exchange

    @asynccontextmanager
    async def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkByteStream]:
        chosen = await self._chosen(destination)
        async with chosen.open_tcp(destination) as stream:
            yield stream

    @asynccontextmanager
    async def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkDatagramSocket]:
        async with self._task.open_udp(destination) as datagrams:
            yield datagrams


class PublishedTaskRoute(NetworkEgressPort, Protocol):
    """A route into a Task's namespace that can also say whether it listens."""

    async def has_listener(
        self, destination: NetworkDestinationRequirement
    ) -> bool: ...


class TaskNetworkEnvironment:
    """One Task's own network environment, and how this Host reaches it.

    Where a Shell session holds a network namespace the Task's own loopback is
    that namespace's, so a Host-side tool reaches a Task-local service only
    through the route the session published. A loopback destination is served
    by that namespace when a socket listens there for it and by the Host's
    loopback otherwise, which is also the whole answer while no session holds a
    namespace: nothing of the Task's own can be listening then. Where the
    platform shares one loopback between the Task and the Host no route is
    published and the Host connects to it directly.

    A route is published for as long as the session that holds it lives. The
    most recently published one is the Task's current environment, so a Task
    that opens a second session addresses the second one.
    """

    def __init__(
        self,
        *,
        task_environment: Mapping[str, str] = _NO_DECLARED_TRUST_ANCHORS,
        policy: NetworkStreamPolicy = DEFAULT_NETWORK_STREAM_POLICY,
    ) -> None:
        self._task_environment = task_environment
        self._policy = policy
        self._published: list[PublishedTaskRoute] = []
        self._host_loopback = TaskLoopbackEgress(
            environment=task_egress_environment(task_environment),
            policy=policy,
        )

    @property
    def trust_environment(self) -> Mapping[str, str]:
        """The Task's declared anchors, for a route that runs in another process.

        Only the two OpenSSL spellings travel: they are what a connection opened
        here consumes, and a route living in another process has to be told them
        because it must not read that process's own environment.
        """

        declared = {
            name: self._task_environment[name].strip()
            for name in (
                OPENSSL_CERTIFICATE_FILE_ENV_NAME,
                OUTBOUND_TLS_DIRECTORY_ENV_NAME,
            )
            if self._task_environment.get(name, "").strip()
        }
        return MappingProxyType(declared)

    @property
    def host_loopback(self) -> TaskLoopbackEgress:
        """The Host's own loopback, dialled directly and never through a proxy."""

        return self._host_loopback

    def publish(self, route: PublishedTaskRoute) -> None:
        """Announce a live route into this Task's own network namespace."""

        self._published.append(route)

    def withdraw(self, route: PublishedTaskRoute) -> None:
        """Retire one route whose session has ended."""

        if route not in self._published:
            return
        self._published.remove(route)

    def route(self) -> NetworkEgressPort:
        """The owner that reaches this Task's loopback destinations now."""

        if not self._published:
            return self._host_loopback
        published = self._published[-1]
        return LoopbackRouting(
            task=published,
            host=self._host_loopback,
            listening=published.has_listener,
        )


async def authorize_network_destination(
    destination: NetworkDestinationRequirement,
    *,
    admission: NetworkPermissionAdmission | None,
    instance_id: InstanceId,
    namespace: NetworkNamespace,
    level: PermissionLevel,
    reason: str | None = None,
) -> None:
    """Admit the actual transport target through the sole object resolver."""
    refuse_unaddressable_destination(destination)
    requirement = network_endpoint_requirement(
        destination,
        instance_id=instance_id,
        namespace=namespace,
        level=level,
    )
    try:
        if admission is None:
            raise PermissionUnavailableError(
                (requirement,), reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
            )
        await admission.require_permissions(
            (requirement,),
            reason=reason or f"Reach {literal_endpoint(destination)}",
            ownership=(requirement,)
            if namespace is NetworkNamespace.TASK
            and destination.names_task_network_environment
            else (),
        )
    except (
        PermissionRequiredError,
        PermissionDeniedError,
        PermissionUnavailableError,
    ) as error:
        raise NetworkEgressDenied(
            str(error), refusal=permission_refusal(error), destination=destination
        ) from error


class ConnectionAdmission(Protocol):
    """Hold one connection from its admission until it closes.

    The Host closes it with a denial once its destination is not allowed.
    """

    def __call__(
        self,
        destination: NetworkDestinationRequirement,
        requirement: PermissionRequirement,
        authorize: Callable[[], Awaitable[None]],
    ) -> AbstractAsyncContextManager[None]: ...


class TaskEgressAuthority(NetworkEgressPort):
    """Authorize each concrete Task transport before routing or connecting.

    Task-local endpoints receive an ownership default through the same resolver;
    explicit denial still wins. The selected route controls the network namespace,
    while DNS pinning keeps the approved public name from changing that route.
    """

    def __init__(
        self,
        *,
        admission: NetworkPermissionAdmission | None = None,
        instance_id: InstanceId = LOCAL_INSTANCE_ID,
        policy: NetworkStreamPolicy = DEFAULT_NETWORK_STREAM_POLICY,
        task_environment: Mapping[str, str] = _NO_DECLARED_TRUST_ANCHORS,
        isolation_released: bool = False,
        upstream_proxy: TaskEgressUpstreamProxy | None = None,
        connections: ConnectionAdmission | None = None,
    ) -> None:
        self._admission = admission
        self._connections = connections
        self._instance_id = instance_id
        self._policy = policy
        self._environment = task_egress_environment(task_environment)
        self._upstream_proxy = upstream_proxy
        self._isolation_released = isolation_released
        self._task_network = TaskNetworkEnvironment(
            task_environment=task_environment,
            policy=policy,
        )

    def with_admission(
        self, admission: NetworkPermissionAdmission
    ) -> NetworkEgressPort:
        """Keep the acquired route and replace only its Host authority source."""
        rebound = copy(self)
        rebound._admission = admission
        return rebound

    def for_operation(self, operation_id: str) -> NetworkEgressPort:
        """Keep this route; ask through the ongoing Operation *operation_id*."""

        admission = self._admission
        if not isinstance(admission, OngoingOperationAdmissionPort):
            return self
        rebound = copy(self)
        rebound._admission = admission.for_operation(operation_id)
        return rebound

    def resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> NetworkEgressPort:
        """Keep this route; admit a resource's own activity under its Context."""

        admission = self._admission
        if not isinstance(admission, ResourceNetworkAdmissionPort):
            return self
        rebound = copy(self)
        rebound._admission = admission.resource_background(resource_is_open)
        return rebound

    def live_or_resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> NetworkEgressPort:
        """Keep this route; once its call is not live, a resource's own admission."""

        admission = self._admission
        if not isinstance(admission, ResourceNetworkAdmissionPort):
            return self
        rebound = copy(self)
        rebound._admission = admission.live_or_resource_background(resource_is_open)
        return rebound

    def holding(self, held: HeldEndpoints) -> NetworkEgressPort:
        """Keep this route; admit what the resource holds without asking."""

        admission = self._admission
        if not isinstance(admission, HeldEndpointAdmissionPort):
            return self
        rebound = copy(self)
        rebound._admission = admission.holding(held)
        return rebound

    def allowed_once(self) -> frozenset[tuple[str, int]]:
        admission = self._admission
        if not isinstance(admission, HeldEndpointAdmissionPort):
            return frozenset()
        return admission.allowed_once()

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._policy

    def for_host_browser(self) -> NetworkEgressPort:
        return _HostBrowserEgress(self)

    def for_host_loopback(self) -> NetworkEgressPort:
        """The authorized way a Task's loopback connection reaches the Host's."""

        return HostLoopbackEgress(lambda: self)

    @asynccontextmanager
    async def _open_host_browser_tcp(
        self, destination: NetworkDestinationRequirement
    ) -> AsyncIterator[NetworkByteStream]:
        port = required_port(destination, location="Host browser transport")
        async with self.admitted(destination, namespace=NetworkNamespace.HOST):
            addresses, proxy = await self._connection_plan(destination, port)
            async with connect_tcp(
                addresses,
                port,
                policy=self._policy,
                proxy=proxy,
            ) as stream:
                yield stream

    @property
    def task_network(self) -> TaskNetworkEnvironment:
        """This Task's own network environment, which a session's route joins."""

        return self._task_network

    async def authorize(
        self,
        destination: NetworkDestinationRequirement,
        *,
        level: PermissionLevel = PermissionLevel.READ_WRITE,
    ) -> None:
        await authorize_network_destination(
            destination,
            admission=self._admission,
            instance_id=self._instance_id,
            namespace=NetworkNamespace.TASK,
            level=level,
        )

    @asynccontextmanager
    async def admitted(
        self,
        destination: NetworkDestinationRequirement,
        *,
        level: PermissionLevel = PermissionLevel.READ_WRITE,
        namespace: NetworkNamespace = NetworkNamespace.TASK,
    ) -> AsyncIterator[None]:
        """Admit one connection for as long as it stays open."""

        authorize = partial(
            authorize_network_destination,
            destination,
            admission=self._admission,
            instance_id=self._instance_id,
            namespace=namespace,
            level=level,
        )
        if self._connections is None:
            await authorize()
            yield
            return
        requirement = network_endpoint_requirement(
            destination,
            instance_id=self._instance_id,
            namespace=namespace,
            level=level,
        )
        async with self._connections(destination, requirement, authorize):
            yield

    async def _connection_plan(
        self,
        destination: NetworkDestinationRequirement,
        port: int,
    ) -> tuple[tuple[str, ...], TaskEgressUpstreamProxy | None]:
        proxy = self._upstream_proxy
        if destination.names_task_network_environment or (
            proxy is not None and proxy.bypasses(destination.host)
        ):
            proxy = None
        if self._isolation_released and proxy is not None and proxy.remote_dns:
            return (destination.host,), proxy
        return await self._pin(destination, port), proxy

    async def _pin(
        self,
        destination: NetworkDestinationRequirement,
        port: int,
        *,
        socket_type: socket.SocketKind = socket.SOCK_STREAM,
    ) -> tuple[str, ...]:
        """Resolve one admitted endpoint into the addresses it may connect to.

        Admission read the name an Agent wrote, and this is not a second
        admission on a literal: a resolved address is only required to be read
        the way the admitted name was read. Two classes are therefore refused
        after resolution — the link-local class no permission grants, which a
        name pointing at a credential oracle would otherwise walk straight
        past, and the Task's own network environment, which a Task addresses by
        naming it and never by an outside name that points into it.
        """

        with anyio.fail_after(self._policy.connect_timeout_seconds):
            resolved = await anyio.getaddrinfo(
                destination.host,
                port,
                type=socket_type,
            )
        addresses = tuple(dict.fromkeys(str(entry[4][0]) for entry in resolved))
        for address in addresses:
            reading = NetworkDestinationRequirement(
                host=address,
                port=port,
            )
            if reading.unaddressable_from_a_task:
                raise NetworkEgressDenied(
                    "network_egress.py:TaskEgressAuthority._pin: the admitted "
                    "name resolves into an address class that is unaddressable "
                    "from a Task, so no Network permission grants the connection; "
                    f"destination={destination.matcher_candidate!r} "
                    f"resolved={address!r} addresses={addresses!r}"
                )
            if (
                reading.names_task_network_environment
                != destination.names_task_network_environment
            ):
                raise NetworkEgressDenied(
                    "network_egress.py:TaskEgressAuthority._pin: the admitted "
                    "name resolves outside the address class it was admitted in; "
                    f"destination={destination.matcher_candidate!r} "
                    f"admitted_as_task_local="
                    f"{destination.names_task_network_environment} "
                    f"resolved={address!r} resolved_as_task_local="
                    f"{reading.names_task_network_environment} "
                    f"addresses={addresses!r}"
                )
        return addresses

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        destination = http_destination(head.url)
        async with self.admitted(
            destination,
            level=PermissionLevel.READ
            if head.access is NetworkHttpAccess.READ
            else PermissionLevel.READ_WRITE,
        ):
            if destination.names_task_network_environment:
                async with self._task_network.route().open_http(head, body) as internal:
                    yield internal
                return
            port = required_port(
                destination,
                location="network_egress.py:TaskEgressAuthority.open_http",
            )
            addresses, proxy = await self._connection_plan(destination, port)
            async with stream_http(
                head,
                body,
                policy=self._policy,
                environment=self._environment,
                addresses=addresses,
                proxy=proxy,
            ) as exchange:
                yield exchange

    @asynccontextmanager
    async def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkByteStream]:
        port = required_port(
            destination,
            location="network_egress.py:TaskEgressAuthority.open_tcp",
        )
        async with self.admitted(destination):
            if destination.names_task_network_environment:
                async with self._task_network.route().open_tcp(destination) as internal:
                    yield internal
                return
            addresses, proxy = await self._connection_plan(destination, port)
            async with connect_tcp(
                addresses,
                port,
                policy=self._policy,
                proxy=proxy,
            ) as stream:
                yield stream

    @asynccontextmanager
    async def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkDatagramSocket]:
        port = required_port(
            destination,
            location="network_egress.py:TaskEgressAuthority.open_udp",
        )
        async with self.admitted(destination):
            if destination.names_task_network_environment:
                async with self._task_network.route().open_udp(destination) as internal:
                    yield internal
                return
            addresses = await self._pin(
                destination,
                port,
                socket_type=socket.SOCK_DGRAM,
            )
            async with connect_udp(addresses, port, policy=self._policy) as datagrams:
                yield datagrams


class HostLoopbackEgress(NetworkEgressPort):
    """Carry a Task's loopback destination to the Host's own loopback.

    The destination is an owned Task endpoint, so it is admitted by the same
    authority as every Task destination and needs no stored rule: the network
    setting and an explicit denial refuse it before any connection is made, and
    no approval is ever requested for it. It is dialled directly and never
    through the upstream proxy. A datagram is not forwarded.
    """

    def __init__(self, authority: Callable[[], TaskEgressAuthority]) -> None:
        self._authority = authority

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._authority().policy

    @staticmethod
    def _require_task_local(destination: NetworkDestinationRequirement) -> None:
        if not destination.names_task_network_environment:
            raise NetworkEgressDenied(
                "network_egress.py:HostLoopbackEgress: this owner carries only a "
                "loopback destination; "
                f"requested={destination.matcher_candidate!r}"
            )

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        destination = http_destination(head.url)
        self._require_task_local(destination)
        authority = self._authority()
        async with authority.admitted(
            destination,
            level=PermissionLevel.READ
            if head.access is NetworkHttpAccess.READ
            else PermissionLevel.READ_WRITE,
        ):
            async with authority.task_network.host_loopback.open_http(
                head, body
            ) as exchange:
                yield exchange

    @asynccontextmanager
    async def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkByteStream]:
        self._require_task_local(destination)
        authority = self._authority()
        async with authority.admitted(destination):
            async with authority.task_network.host_loopback.open_tcp(
                destination
            ) as stream:
                yield stream

    def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AbstractAsyncContextManager[NetworkDatagramSocket]:
        raise NetworkEgressDenied(
            "network_egress.py:HostLoopbackEgress.open_udp: a datagram to "
            "loopback stays in the Task's own network namespace; "
            f"requested={destination.matcher_candidate!r}"
        )


class _HostBrowserEgress(NetworkEgressPort):
    """One HTTP proxy protocol over the original current Host authority."""

    def __init__(self, authority: TaskEgressAuthority) -> None:
        self._authority = authority

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._authority.policy

    def open_tcp(
        self, destination: NetworkDestinationRequirement
    ) -> AbstractAsyncContextManager[NetworkByteStream]:
        return self._authority._open_host_browser_tcp(destination)

    def open_http(
        self, head: NetworkHttpRequestHead, body: AsyncIterator[bytes]
    ) -> AbstractAsyncContextManager[NetworkHttpExchange]:
        raise ValueError("Browser projection carries only the HTTP proxy TCP stream")

    def open_udp(
        self, destination: NetworkDestinationRequirement
    ) -> AbstractAsyncContextManager[NetworkDatagramSocket]:
        raise ValueError("Browser projection does not carry datagrams")


class HostConfiguredEgress(HostConfiguredEgressPort):
    """Own one destination an operator closed in configuration.

    A Task selects among configured names and cannot construct one of these
    endpoints, so there is no decision left for a permission to carry: no
    Network permission is evaluated here, and a Network deny, which refuses a
    Task's own egress, has no input on this owner. The endpoint
    is validated where configuration is parsed rather than at the first
    connection, and every stream it opens is framed by the one shared
    ``NetworkStreamPolicy``.

    It dials the literal an operator wrote and never reads the Task's reading
    of it: a mailbox configured at ``127.0.0.1`` is the Host's own loopback
    service, not the Task's network environment.

    Its environment is the Host's own. No Task's declaration reaches this
    owner, and the Host's proxy and trust configuration is honoured because an
    operator-configured connection is the Host's connection.
    """

    def __init__(
        self,
        *,
        endpoint: NetworkDestinationRequirement,
        policy: NetworkStreamPolicy = DEFAULT_NETWORK_STREAM_POLICY,
        proxy: TaskEgressUpstreamProxy | None = None,
    ) -> None:
        port = endpoint.port
        if port is None:
            raise ValueError(
                "network_egress.py:HostConfiguredEgress.__init__: a configured "
                "endpoint needs a concrete port; expected 1-65535, got none; "
                f"endpoint={literal_endpoint(endpoint)!r}"
            )
        self._endpoint = endpoint
        self._port = port
        self._policy = policy
        self._proxy = proxy

    @cached_property
    def _environment(self) -> EgressEnvironment:
        """The Host trust store, read when a connection needs it.

        Reading it is filesystem I/O against whatever ``SSL_CERT_FILE`` the
        machine inherited, so an owner constructed at composition time — the
        Dashboard origin is one — would make an operator's trust configuration
        decide whether this process starts at all. It is one context per owner
        either way.
        """

        return host_process_egress_environment()

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._policy

    @property
    def endpoint(self) -> NetworkDestinationRequirement:
        """The one endpoint configuration closed for this owner."""

        return self._endpoint

    def _upstream_proxy(self) -> TaskEgressUpstreamProxy | None:
        """The Host-selected proxy, never used for loopback destinations."""

        if self._proxy is None or self._endpoint.names_task_network_environment:
            return None
        if self._proxy.bypasses(self._endpoint.host):
            return None
        return self._proxy

    def _require_configured_endpoint(
        self,
        destination: NetworkDestinationRequirement,
    ) -> None:
        if destination == self._endpoint:
            return
        raise NetworkEgressDenied(
            "network_egress.py:HostConfiguredEgress._require_configured_endpoint: "
            "this egress carries only the endpoint configuration closed for it; "
            f"expected={literal_endpoint(self._endpoint)!r} "
            f"requested={literal_endpoint(destination)!r}"
        )

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        self._require_configured_endpoint(http_destination(head.url))
        async with stream_http(
            head,
            body,
            policy=self._policy,
            environment=self._environment,
            addresses=(self._endpoint.host,),
            proxy=self._upstream_proxy(),
        ) as exchange:
            yield exchange

    @asynccontextmanager
    async def open_http_for_task_destination(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
        task_destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkHttpExchange]:
        """Open a Task-facing URL through this Host endpoint without rewriting it."""

        actual_destination = http_destination(head.url)
        if actual_destination != task_destination:
            raise NetworkEgressDenied(
                "network_egress.py:HostConfiguredEgress.open_http_for_task_destination: "
                "the HTTP destination does not match the configured Task route; "
                f"expected={literal_endpoint(task_destination)!r} "
                f"actual={literal_endpoint(actual_destination)!r}"
            )
        async with stream_http(
            head,
            body,
            policy=self._policy,
            environment=self._environment,
            addresses=(self._endpoint.host,),
            proxy=self._upstream_proxy(),
        ) as exchange:
            yield exchange

    @asynccontextmanager
    async def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkByteStream]:
        self._require_configured_endpoint(destination)
        async with connect_tcp(
            (self._endpoint.host,),
            self._port,
            policy=self._policy,
            proxy=self._upstream_proxy(),
        ) as stream:
            yield stream

    @asynccontextmanager
    async def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkDatagramSocket]:
        self._require_configured_endpoint(destination)
        async with connect_udp(
            (self._endpoint.host,), self._port, policy=self._policy
        ) as datagrams:
            yield datagrams


class TaskSessionEgressRouter(NetworkEgressPort):
    """Route explicit session-controlled routes before ordinary Task egress."""

    def __init__(
        self,
        *,
        task_egress: TaskEgressAuthority,
        routes: TaskSessionNetworkRoutes,
    ) -> None:
        self._task_egress = task_egress
        controlled: dict[str, TaskSessionControlledEgressRoute] = {}
        for route in routes.controlled:
            key = route.task_destination.matcher_candidate
            if key in controlled:
                raise ValueError(
                    "network_egress.py:TaskSessionEgressRouter: duplicate Task "
                    f"destination; destination={key!r}"
                )
            controlled[key] = route
        self._controlled_routes = MappingProxyType(controlled)

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._task_egress.policy

    def for_host_loopback(self) -> NetworkEgressPort:
        """The authorized Host loopback owner, following the current authority."""

        return HostLoopbackEgress(lambda: self._task_egress)

    def refresh_task_authority(self, authority: TaskEgressAuthority) -> None:
        """Install the current activation grant snapshot for this live session."""

        self._task_egress = authority

    def _controlled_route_for(
        self, destination: NetworkDestinationRequirement
    ) -> TaskSessionControlledEgressRoute | None:
        return self._controlled_routes.get(destination.matcher_candidate)

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        destination = http_destination(head.url)
        controlled_route = self._controlled_route_for(destination)
        if controlled_route is None:
            async with self._task_egress.open_http(head, body) as exchange:
                yield exchange
            return
        await self._task_egress.authorize(
            destination,
            level=PermissionLevel.READ
            if head.access is NetworkHttpAccess.READ
            else PermissionLevel.READ_WRITE,
        )
        host_egress = HostConfiguredEgress(
            endpoint=controlled_route.host_source,
            policy=self.policy,
        )
        async with host_egress.open_http_for_task_destination(
            head, body, destination
        ) as exchange:
            yield exchange

    @asynccontextmanager
    async def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkByteStream]:
        controlled_route = self._controlled_route_for(destination)
        if controlled_route is None:
            async with self._task_egress.open_tcp(destination) as stream:
                yield stream
            return
        await self._task_egress.authorize(destination)
        host_egress = HostConfiguredEgress(
            endpoint=controlled_route.host_source,
            policy=self.policy,
        )
        async with host_egress.open_tcp(controlled_route.host_source) as stream:
            yield stream

    @asynccontextmanager
    async def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AsyncIterator[NetworkDatagramSocket]:
        controlled_route = self._controlled_route_for(destination)
        if controlled_route is None:
            async with self._task_egress.open_udp(destination) as datagrams:
                yield datagrams
            return
        await self._task_egress.authorize(destination)
        host_egress = HostConfiguredEgress(
            endpoint=controlled_route.host_source,
            policy=self.policy,
        )
        async with host_egress.open_udp(controlled_route.host_source) as datagrams:
            yield datagrams


def bind_host_configured_egress(
    proxy: TaskEgressUpstreamProxy | None,
) -> HostConfiguredEgressFactory:
    """Close Host-configured egress over the startup-resolved proxy."""

    def factory(endpoint: NetworkDestinationRequirement) -> HostConfiguredEgress:
        return HostConfiguredEgress(endpoint=endpoint, proxy=proxy)

    return factory


def host_configured_egress(
    endpoint: NetworkDestinationRequirement,
) -> HostConfiguredEgress:
    """The one implementation of ``HostConfiguredEgressFactory``.

    The composition root binds :func:`bind_host_configured_egress` over the
    startup-resolved proxy. Tests and loopback helpers call this unbound form,
    which dials the configured endpoint directly.
    """

    return HostConfiguredEgress(endpoint=endpoint)


__all__ = [
    "EgressEnvironment",
    "HostConfiguredEgress",
    "HostLoopbackEgress",
    "LoopbackRouting",
    "PublishedTaskRoute",
    "TaskEgressAuthority",
    "TaskLoopbackEgress",
    "TaskNetworkEnvironment",
    "TaskSessionEgressRouter",
    "UpstreamByteStream",
    "UpstreamDatagramSocket",
    "authorize_network_destination",
    "bind_host_configured_egress",
    "connect_tcp",
    "connect_udp",
    "host_configured_egress",
    "host_process_egress_environment",
    "literal_endpoint",
    "required_port",
    "stream_http",
    "streamed_response_headers",
    "task_egress_environment",
    "task_local_addresses",
]
