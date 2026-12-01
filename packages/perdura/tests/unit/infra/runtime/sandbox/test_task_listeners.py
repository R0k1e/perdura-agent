"""Listening-table reading and the routing choice that rests on it.

The kernel tables are fed as text, so the parsing is exercised on any platform.
"""

from __future__ import annotations

import socket
import sys

import pytest
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.infra.runtime.sandbox.task_listeners import (
    has_listener,
    parse_listeners,
)

_HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
_TCP = (
    _HEADER
    # 127.0.0.1:8000 listening, 0.0.0.0:9000 listening, 127.0.0.1:7000 established.
    + "   0: 0100007F:1F40 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 1 1 0 100 0 0 10 0\n"
    + "   1: 00000000:2328 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 2 1 0 100 0 0 10 0\n"
    + "   2: 0100007F:1B58 0100007F:C350 01 00000000:00000000 00:00000000 00000000 1000 0 3 1 0 100 0 0 10 0\n"
)
_TCP6 = (
    _HEADER
    # [::1]:5173 listening and [::]:6000 listening.
    + "   0: 00000000000000000000000001000000:1435 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 4 1 0 100 0 0 10 0\n"
    + "   1: 00000000000000000000000000000000:1770 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 5 1 0 100 0 0 10 0\n"
)


def _destination(port: int, host: str = "localhost") -> NetworkDestinationRequirement:
    return NetworkDestinationRequirement(host=host, port=port)


def _has_listener(destination: NetworkDestinationRequirement) -> bool:
    return has_listener(destination, read_tables=lambda: (_TCP, _TCP6))


def test_only_listening_sockets_are_listeners() -> None:
    found = {(str(address), port) for address, port in parse_listeners(_TCP)}

    assert found == {("127.0.0.1", 8000), ("0.0.0.0", 9000)}


def test_an_ipv6_table_is_decoded_word_by_word() -> None:
    found = {(str(address), port) for address, port in parse_listeners(_TCP6)}

    assert found == {("::1", 5173), ("::", 6000)}


@pytest.mark.parametrize(
    ("destination", "expected"),
    [
        (_destination(8000), True),  # a name is tried on both families
        (_destination(8000, "127.0.0.1"), True),
        (_destination(8000, "127.0.0.9"), False),  # bound to one address only
        (_destination(9000, "127.0.0.9"), True),  # wildcard accepts any 127/8
        (_destination(5173), True),  # reached through ::1
        (_destination(5173, "127.0.0.1"), False),
        (_destination(6000, "127.0.0.1"), True),  # `::` accepts IPv4 too
        (_destination(7000), False),  # established, not listening
        (_destination(11434), False),
    ],
)
def test_a_destination_is_listening_when_a_socket_would_accept_it(
    destination: NetworkDestinationRequirement, expected: bool
) -> None:
    assert _has_listener(destination) is expected


def test_a_destination_without_a_port_is_never_listening() -> None:
    assert not _has_listener(NetworkDestinationRequirement(host="localhost"))


def test_an_undecodable_line_is_not_a_listener() -> None:
    table = _HEADER + "   0: ZZZZ:1F40 00000000:0000 0A rest\n"

    assert parse_listeners(table) == frozenset()


def test_the_real_table_sees_a_socket_this_process_listens_on() -> None:
    """Whatever the platform exposes, a listener of our own is found if it can be read."""

    if not sys.platform.startswith("linux"):
        pytest.skip("the kernel listening table is a Linux interface")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])
        assert has_listener(_destination(port, "127.0.0.1"))
