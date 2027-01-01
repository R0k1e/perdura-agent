"""Read which TCP sockets listen in this process's own network namespace.

The Task gateway runs inside the Task's network namespace, so its
``/proc/net/tcp`` and ``/proc/net/tcp6`` are that namespace's listening table.
Reading it answers whether the Task has a server on a loopback port without
connecting to it: a connection would consume a one-shot server and would make
the Task's own server see a probe.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable
from pathlib import Path

from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.infra.runtime.sandbox.loopback_egress import task_local_addresses

_LISTEN_STATE = "0A"
_TCP_TABLE = Path("/proc/net/tcp")
_TCP6_TABLE = Path("/proc/net/tcp6")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Listener = tuple[IPAddress, int]


def _decode_address(hex_address: str) -> IPAddress:
    """Decode a kernel table address: each 32-bit word is host (little) endian."""

    raw = bytes.fromhex(hex_address)
    words = [raw[index : index + 4][::-1] for index in range(0, len(raw), 4)]
    packed = b"".join(words)
    if len(packed) == 4:
        return ipaddress.IPv4Address(packed)
    return ipaddress.IPv6Address(packed)


def parse_listeners(table: str) -> frozenset[Listener]:
    """The ``(address, port)`` of every listening socket in one kernel table."""

    listeners: set[Listener] = set()
    for line in table.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 4 or fields[3] != _LISTEN_STATE:
            continue
        hex_address, _, hex_port = fields[1].partition(":")
        try:
            listeners.add((_decode_address(hex_address), int(hex_port, 16)))
        except ValueError:
            # Boundary normalization: a line this reader cannot decode is not
            # a listener it can vouch for.
            continue
    return frozenset(listeners)


def _accepts(listener: IPAddress, wanted: IPAddress) -> bool:
    """Whether a socket bound to ``listener`` accepts a connection to ``wanted``."""

    if listener.is_unspecified:
        # ``::`` accepts both families by default; ``0.0.0.0`` accepts IPv4.
        return listener.version == 6 or wanted.version == 4
    if isinstance(listener, ipaddress.IPv6Address) and listener.ipv4_mapped:
        listener = listener.ipv4_mapped
    return listener == wanted


def is_listening(
    listeners: frozenset[Listener],
    addresses: tuple[str, ...],
    port: int,
) -> bool:
    """Whether any of ``addresses`` on ``port`` has a listening socket."""

    for text in addresses:
        wanted = ipaddress.ip_address(text)
        for address, listening_port in listeners:
            if listening_port == port and _accepts(address, wanted):
                return True
    return False


def _read_tables() -> tuple[str, ...]:
    tables: list[str] = []
    for table in (_TCP_TABLE, _TCP6_TABLE):
        try:
            tables.append(table.read_text(encoding="ascii"))
        except OSError:
            # An address family this namespace lacks has no table to read.
            continue
    return tuple(tables)


def has_listener(
    destination: NetworkDestinationRequirement,
    *,
    read_tables: Callable[[], tuple[str, ...]] = _read_tables,
) -> bool:
    """Whether a Task socket listens for this loopback destination's port."""

    port = destination.port
    if port is None:
        return False
    listeners: set[Listener] = set()
    for table in read_tables():
        listeners |= parse_listeners(table)
    return is_listening(frozenset(listeners), task_local_addresses(destination), port)


async def listening(destination: NetworkDestinationRequirement) -> bool:
    """:func:`has_listener` against this namespace, shaped for a routing owner."""

    return has_listener(destination)
