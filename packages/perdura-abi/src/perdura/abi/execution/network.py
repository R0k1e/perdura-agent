"""Host-owned network capability contracts for sandbox-mediated egress."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum, unique
from typing import Annotated, Protocol
from urllib.parse import unquote, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    StringConstraints,
    field_validator,
    model_validator,
)

_HostText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=253)
]
_HOST_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")

TASK_LOCAL_HOST = "localhost"
"""The one canonical spelling of a Task's own network environment."""

_TASK_LOCAL_HOST_NAMES = frozenset({TASK_LOCAL_HOST, "ip6-localhost", "ip6-loopback"})


def _unwrap_ipv4_mapped(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if not isinstance(address, ipaddress.IPv6Address):
        return address
    mapped = address.ipv4_mapped
    if mapped is None:
        return address
    return mapped


@unique
class _TaskAddressClass(StrEnum):
    """How a Task reads one host. Total, and the three cases are exclusive."""

    TASK_LOCAL = "task_local"
    UNADDRESSABLE = "unaddressable"
    EXTERNAL = "external"


def _task_address_class(host: str) -> _TaskAddressClass:
    """Read one spelling-normalized host in the Task's own context.

    The sole authority for that reading: the matcher candidate, the coverage
    test and both classifiers ask this instead of matching a loopback or
    link-local vocabulary of their own.

    RFC 1122 assigns the whole ``127.0.0.0/8`` block to the loopback function
    and forbids it on the wire, so every address in it names the Task rather
    than a reachable peer; ``is_loopback`` states that for both families. A
    name is read as itself: what it resolves to is decided where it is
    resolved, not here.
    """

    if host in _TASK_LOCAL_HOST_NAMES:
        return _TaskAddressClass.TASK_LOCAL
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        return _TaskAddressClass.EXTERNAL
    address = _unwrap_ipv4_mapped(parsed)
    if address.is_loopback:
        return _TaskAddressClass.TASK_LOCAL
    if address.is_link_local:
        return _TaskAddressClass.UNADDRESSABLE
    return _TaskAddressClass.EXTERNAL


def _task_facing_host(host: str) -> str:
    """The one host a Task's readings of ``host`` are evaluated against."""

    if _task_address_class(host) is _TaskAddressClass.TASK_LOCAL:
        return TASK_LOCAL_HOST
    return host


def _canonical_dns_spelling(spelled: str, original: str) -> str:
    if not _HOST_PATTERN.fullmatch(spelled):
        raise ValueError(
            "network.py:NetworkDestinationRequirement.host: expected a DNS name "
            f"or IP address; host={original!r} normalized={spelled!r}"
        )
    if ".." in spelled:
        raise ValueError(
            "network.py:NetworkDestinationRequirement.host: a DNS label is never "
            f"empty; host={original!r} normalized={spelled!r}"
        )
    return spelled


NetworkHeaders = tuple[tuple[str, str], ...]
"""Ordered header values. A repeated name keeps every value in wire order."""


class NetworkDestinationRequirement(BaseModel):
    """One network destination an Agent request, a committed policy, or a
    Dashboard-authored grant names. ``port=None`` is a discrete "every port on
    this host" sentinel, not a pattern: it is orthogonal to the regex
    ``destination_matcher`` selector a run-request declares.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    host: _HostText
    port: Annotated[int, Field(ge=1, le=65535)] | None = None

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        """Keep the literal that was written, normalized only for spelling.

        Case, a trailing dot, and the spelling of an IP literal (compressed
        IPv6, IPv4-mapped IPv6 unwrapped) carry no information, so they are not
        part of a destination. What a literal *means* to a Task is a reading of
        this value and never the value itself: an operator who configured
        ``127.0.0.1`` is dialled at ``127.0.0.1``.
        """

        spelled = value.rstrip(".").lower()
        try:
            parsed = ipaddress.ip_address(spelled)
        except ValueError:
            try:
                canonical = spelled.encode("idna").decode("ascii")
            except UnicodeError as error:
                raise ValueError(
                    "Network destination has an invalid DNS spelling"
                ) from error
            return _canonical_dns_spelling(canonical, value)
        return str(_unwrap_ipv4_mapped(parsed))

    def covers(self, host: str, port: int | None) -> bool:
        """Whether this destination's authority reaches ``host`` at ``port``.

        Both hosts are read the way a Task reads them, so one grant reaches
        every loopback spelling of the Task's own network environment.

        ``port=None`` asks about an all-ports authority itself (a destination
        that is asking whether it is covered, not a live connection): only an
        equally unrestricted destination satisfies that ask. A concrete
        ``port`` is satisfied by an unrestricted destination or an exact
        match. The sole authority for port-wildcard matching: every site that
        decides whether a stored or requested destination reaches a concrete
        host:port calls this instead of comparing ``.port`` directly.
        """

        if _task_facing_host(self.host) != _task_facing_host(host):
            return False
        if port is None:
            return self.port is None
        return self.port is None or self.port == port

    @property
    def matcher_candidate(self) -> str:
        """Stable endpoint key used by pinned routes and diagnostics.

        Task loopback spellings share one host component. The separator cannot
        occur in a normalized host, preserving unambiguous host and port keys.
        """

        port = "*" if self.port is None else str(self.port)
        return f"{_task_facing_host(self.host)}|{port}"

    @property
    def names_task_network_environment(self) -> bool:
        """Whether this destination is the Task's own network environment.

        The sole authority for that classification: every Task path decides
        Task-local versus external by reading this instead of comparing hosts,
        matching a loopback spelling, or asking a platform.
        """

        return _task_address_class(self.host) is _TaskAddressClass.TASK_LOCAL

    @property
    def unaddressable_from_a_task(self) -> bool:
        """Whether no Task reaches this destination and no permission grants it.

        Link-local is neither the Task's own network environment nor an
        ordinary external endpoint: on a cloud host ``169.254.169.254`` is the
        instance metadata service, which hands credentials to anything that can
        connect to it, so reachability to it is not an authorization a model can
        express. The sole authority for that class: an egress owner refuses on
        this instead of carrying an address block of its own.
        """

        return _task_address_class(self.host) is _TaskAddressClass.UNADDRESSABLE


class TaskSessionControlledEgressRoute(BaseModel):
    """A Host route applied only after ordinary Task endpoint authorization."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_destination: NetworkDestinationRequirement
    host_source: NetworkDestinationRequirement

    @model_validator(mode="after")
    def _validate_route(self) -> TaskSessionControlledEgressRoute:
        if self.task_destination.names_task_network_environment:
            raise ValueError(
                "network.py:TaskSessionControlledEgressRoute.task_destination: "
                "expected an external Task endpoint; "
                f"destination={self.task_destination.matcher_candidate!r}"
            )
        if self.host_source.host != "127.0.0.1":
            raise ValueError(
                "network.py:TaskSessionControlledEgressRoute.host_source: expected "
                f"Host loopback 127.0.0.1; host={self.host_source.host!r}"
            )
        if self.task_destination.port is None or self.host_source.port is None:
            raise ValueError(
                "network.py:TaskSessionControlledEgressRoute: both route endpoints "
                "require concrete ports"
            )
        return self


class TaskSessionNetworkRoutes(BaseModel):
    """The complete volatile Host route set for one Task session."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    controlled: tuple[TaskSessionControlledEgressRoute, ...] = ()


_UPSTREAM_PROXY_SCHEMES = ("http", "socks5", "socks5h")
_SOCKS_FIELD_MAX_BYTES = 255


def _normalize_task_egress_upstream_proxy(value: str) -> str:
    parsed = urlsplit(value)
    scheme = parsed.scheme.lower()
    if scheme not in _UPSTREAM_PROXY_SCHEMES:
        raise ValueError(
            "network.py:TaskEgressUpstreamProxy.endpoint: expected an http://, "
            f"socks5:// or socks5h:// endpoint; scheme={parsed.scheme!r}"
        )
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(
            "network.py:TaskEgressUpstreamProxy.endpoint: path, query and "
            "fragment are not supported; expected scheme://host:port"
        )
    host = parsed.hostname
    if host is None or not host:
        raise ValueError(
            "network.py:TaskEgressUpstreamProxy.endpoint: a host is required"
        )
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError(
            "network.py:TaskEgressUpstreamProxy.endpoint: expected a concrete "
            "port in the range 1-65535"
        ) from error
    if port is None or not 1 <= port <= 65535:
        raise ValueError(
            "network.py:TaskEgressUpstreamProxy.endpoint: expected a concrete "
            "port in the range 1-65535"
        )
    userinfo = ""
    if "@" in parsed.netloc:
        raw_userinfo = parsed.netloc.rpartition("@")[0]
        username, _, password = raw_userinfo.partition(":")
        if not username:
            raise ValueError(
                "network.py:TaskEgressUpstreamProxy.endpoint: credentials need "
                "a username"
            )
        for field in (unquote(username), unquote(password)):
            if len(field.encode("utf-8")) > _SOCKS_FIELD_MAX_BYTES:
                raise ValueError(
                    "network.py:TaskEgressUpstreamProxy.endpoint: a credential "
                    f"is longer than {_SOCKS_FIELD_MAX_BYTES} bytes"
                )
        userinfo = f"{raw_userinfo}@"
    try:
        normalized_ip = ipaddress.ip_address(host)
    except ValueError:
        normalized_host = _canonical_dns_spelling(host.lower(), host)
    else:
        normalized_host = str(normalized_ip)
    if ":" in normalized_host:
        normalized_host = f"[{normalized_host}]"
    return f"{scheme}://{userinfo}{normalized_host}:{port}"


class TaskEgressUpstreamProxy(BaseModel):
    """One Host-side HTTP or SOCKS5 proxy for Task external egress.

    The endpoint may carry ``user:password@`` credentials. They are never part
    of ``repr`` or of :attr:`diagnostic_endpoint`; only the dialer reads them.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        hide_input_in_errors=True,
    )

    endpoint: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)
    ] = Field(repr=False)
    no_proxy: tuple[str, ...] = ()
    """``NO_PROXY`` entries: destinations reached directly, as httpx reads them."""

    @field_validator("endpoint")
    @classmethod
    def _validate_endpoint(cls, value: str) -> str:
        return _normalize_task_egress_upstream_proxy(value)

    @field_validator("no_proxy")
    @classmethod
    def _normalize_no_proxy(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(item.strip().lower() for item in value if item.strip())

    def bypasses(self, host: str) -> bool:
        """Whether ``NO_PROXY`` names ``host``, which is then reached directly."""

        name = host.strip("[]").rstrip(".").lower()
        try:
            address = ipaddress.ip_address(name)
        except ValueError:
            address = None
        for entry in self.no_proxy:
            if entry == "*":
                return True
            pattern = entry
            if pattern.startswith("[") and "]" in pattern:
                pattern = pattern[1:].partition("]")[0]
            elif pattern.count(":") == 1:
                pattern = pattern.partition(":")[0]
            if address is not None and "/" in pattern:
                try:
                    if address in ipaddress.ip_network(pattern, strict=False):
                        return True
                except ValueError:
                    pass
                continue
            pattern = pattern.removeprefix("*").removeprefix(".").rstrip(".")
            if not pattern:
                continue
            if name == pattern or (address is None and name.endswith("." + pattern)):
                return True
        return False

    @property
    def scheme(self) -> str:
        """``http``, ``socks5`` or ``socks5h``."""

        return urlsplit(self.endpoint).scheme

    @property
    def is_socks(self) -> bool:
        return self.scheme != "http"

    @property
    def remote_dns(self) -> bool:
        """Whether the proxy resolves names (``socks5h``, and HTTP CONNECT)."""

        return self.scheme != "socks5"

    @property
    def username(self) -> str | None:
        raw = urlsplit(self.endpoint).username
        return None if raw is None else unquote(raw)

    @property
    def password(self) -> str:
        raw = urlsplit(self.endpoint).password
        return "" if raw is None else unquote(raw)

    @property
    def host(self) -> str:
        """The validated proxy host, without credentials or URL decorations."""

        hostname = urlsplit(self.endpoint).hostname
        if hostname is None:  # pragma: no cover - construction validates this
            raise RuntimeError("TaskEgressUpstreamProxy endpoint has no host")
        return hostname

    @property
    def port(self) -> int:
        """The validated proxy TCP port."""

        port = urlsplit(self.endpoint).port
        if port is None:  # pragma: no cover - construction validates this
            raise RuntimeError("TaskEgressUpstreamProxy endpoint has no port")
        return port

    @property
    def diagnostic_endpoint(self) -> str:
        """Scheme, host and port only: safe for logs and records."""

        host = self.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{self.scheme}://{host}:{self.port}"


class TaskEgressProxySetting(RootModel[str]):
    """One user-facing startup selection for the Task egress route.

    ``auto`` resolves the Host's standard proxy environment at startup,
    ``direct`` disables the upstream route explicitly, and any other value is
    the validated fixed ``http://host:port`` endpoint accepted by
    :class:`TaskEgressUpstreamProxy`. The scalar root keeps YAML configuration
    legible while the validator leaves one typed transport value at the
    runtime boundary.
    """

    root: str

    model_config = ConfigDict(hide_input_in_errors=True)

    @field_validator("root")
    @classmethod
    def _validate_setting(cls, value: str) -> str:
        normalized = value.strip()
        if normalized in {"auto", "direct"}:
            return normalized
        try:
            return TaskEgressUpstreamProxy(endpoint=normalized).endpoint
        except ValueError:
            raise ValueError(
                "expected auto, direct, or an http://, socks5:// or socks5h:// proxy endpoint"
            ) from None

    @property
    def is_auto(self) -> bool:
        """Whether the startup Host snapshot should supply the route."""

        return self.root == "auto"

    @property
    def is_direct(self) -> bool:
        """Whether the route is explicitly disabled."""

        return self.root == "direct"

    def fixed_proxy(self) -> TaskEgressUpstreamProxy | None:
        """Return the fixed route, or ``None`` for ``auto``/``direct``."""

        if self.is_auto or self.is_direct:
            return None
        return TaskEgressUpstreamProxy(endpoint=self.root)


class _NetworkHttpHead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    headers: NetworkHeaders = ()

    def header_values(self, name: str) -> tuple[str, ...]:
        """Every value carried under ``name``, in wire order.

        The sole authority for header lookup: a repeated header is a list of
        values, so no consumer collapses one by indexing a mapping.
        """

        wanted = name.lower()
        return tuple(value for key, value in self.headers if key.lower() == wanted)


class NetworkHttpTimeoutCaps(BaseModel):
    """Optional caller phase limits, always bounded by the egress owner's policy."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    read: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    write: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    pool: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None


class NetworkHttpAccess(StrEnum):
    """A trusted provider's declared protocol, never inferred from its verb."""

    READ = "read"
    READ_WRITE = "read_write"


class NetworkHttpRequestHead(_NetworkHttpHead):
    """Everything but the body of one upstream HTTP request."""

    method: str = Field(min_length=1)
    url: str = Field(min_length=1)
    timeouts: NetworkHttpTimeoutCaps = NetworkHttpTimeoutCaps()
    access: NetworkHttpAccess = NetworkHttpAccess.READ_WRITE


class NetworkHttpResponseHead(_NetworkHttpHead):
    """Everything but the body of one upstream HTTP response."""

    status_code: int = Field(ge=100, le=599)
    url: str = Field(min_length=1)


@dataclass(frozen=True)
class NetworkHttpExchange:
    """One live upstream HTTP response: an immutable head and a byte stream.

    ``body`` is always an iterator. An empty body is an exhausted iterator,
    never ``None``, so no consumer branches on absence.
    """

    head: NetworkHttpResponseHead
    body: AsyncIterator[bytes]


class NetworkByteStream(Protocol):
    """One live, backpressured, application-protocol-opaque byte stream."""

    async def send(self, data: bytes) -> None: ...

    async def receive(self) -> bytes:
        """The next block, or ``b""`` once the peer has closed its direction."""
        ...

    async def send_eof(self) -> None: ...

    async def aclose(self) -> None: ...


class NetworkDatagramSocket(Protocol):
    """One connected, endpoint-bound datagram flow."""

    async def send(self, data: bytes) -> None: ...

    async def receive(self) -> bytes: ...

    async def aclose(self) -> None: ...


class NetworkStreamPolicy(BaseModel):
    """The one transfer policy shared by every Network stream.

    ``block_bytes`` bounds a single transport block. It is never compared with
    the cumulative size of a transfer: there is no request-total,
    response-total, or TCP-total ceiling anywhere.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_timeout_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    idle_timeout_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    header_bytes: Annotated[int, Field(gt=0)]
    queue_depth: Annotated[int, Field(gt=0)]
    block_bytes: Annotated[int, Field(gt=0)] = 16 * 1024 * 1024


DEFAULT_NETWORK_STREAM_POLICY = NetworkStreamPolicy(
    connect_timeout_seconds=30.0,
    idle_timeout_seconds=300.0,
    header_bytes=256 * 1024,
    queue_depth=8,
)


def network_body(payload: bytes, *, block_bytes: int) -> AsyncIterator[bytes]:
    """Carry already-resident bytes as a stream of at most ``block_bytes`` blocks.

    ``payload=b""`` yields nothing, which is the one empty-body representation.
    """

    if block_bytes <= 0:
        raise ValueError(
            "network.py:network_body: block_bytes must be positive; "
            f"block_bytes={block_bytes!r} payload_size={len(payload)}"
        )
    return _iterate_blocks(payload, block_bytes)


async def _iterate_blocks(payload: bytes, block_bytes: int) -> AsyncIterator[bytes]:
    for start in range(0, len(payload), block_bytes):
        yield payload[start : start + block_bytes]


class NetworkEgressPort(Protocol):
    """The one Network egress contract for streams and datagrams.

    Both entrypoints authorize the same ``NetworkDestinationRequirement``
    through the single Host authority before any upstream connection, and
    neither materializes a whole body.
    """

    @property
    def policy(self) -> NetworkStreamPolicy:
        """The transfer policy every stream this port opens is framed by."""
        ...

    def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AbstractAsyncContextManager[NetworkHttpExchange]: ...

    def open_tcp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AbstractAsyncContextManager[NetworkByteStream]: ...

    def open_udp(
        self,
        destination: NetworkDestinationRequirement,
    ) -> AbstractAsyncContextManager[NetworkDatagramSocket]: ...


__all__ = [
    "DEFAULT_NETWORK_STREAM_POLICY",
    "TASK_LOCAL_HOST",
    "NetworkByteStream",
    "NetworkDatagramSocket",
    "NetworkDestinationRequirement",
    "NetworkEgressPort",
    "NetworkHeaders",
    "NetworkHttpAccess",
    "NetworkHttpExchange",
    "NetworkHttpRequestHead",
    "NetworkHttpResponseHead",
    "NetworkHttpTimeoutCaps",
    "NetworkStreamPolicy",
    "TaskEgressProxySetting",
    "TaskEgressUpstreamProxy",
    "TaskSessionControlledEgressRoute",
    "TaskSessionNetworkRoutes",
    "network_body",
]
