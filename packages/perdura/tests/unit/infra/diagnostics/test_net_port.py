"""Behavior tests for the infrastructure port-owner diagnostic.

Behavioral tests over real listening sockets; no mocking of psutil. The contract
under test: a listener this process may observe is attributed to its owner, and
nothing else is ever attributed. A dedicated fixture process owns each listener
whose PID is asserted, so the worker's concurrent cleanup children cannot inherit
it. An owned process is observable on every supported host without elevated
privileges; ownership stays unidentified only for occupants of another user.
"""

from __future__ import annotations

import contextlib
import ipaddress
import select
import socket
import subprocess
import sys
from collections.abc import Iterator

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.bootstrap.http_server import bind_listen_sockets
from perdura.infra.diagnostics.net_port import PortOccupant, port_owner

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_LISTENER_PROGRAM = """
import socket
import sys

with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
    listener.bind((sys.argv[1], 0))
    listener.listen(1)
    print(listener.getsockname()[1], flush=True)
    sys.stdin.buffer.read(1)
"""


@contextlib.contextmanager
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed isolated Python program owns a local socket until its release pipe closes; it performs no installation or repository acquisition.",
)
def _owned_listener(host: str = "127.0.0.1") -> Iterator[tuple[int, int]]:
    with subprocess.Popen(
        (sys.executable, "-I", "-S", "-c", _LISTENER_PROGRAM, host),
        env=subprocess_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        stdin = child.stdin
        stdout = child.stdout
        if stdin is None or stdout is None:
            raise RuntimeError("Listener fixture pipes were not opened")
        try:
            readable, _, _ = select.select(
                (stdout,), (), (), RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            if not readable:
                raise TimeoutError("Listener fixture did not acknowledge readiness")
            yield int(stdout.readline()), child.pid
        finally:
            stdin.close()
            try:
                assert child.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS) == 0
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
                raise


@contextlib.contextmanager
def _listening_socket(host: str = "127.0.0.1") -> Iterator[int]:
    listen_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listen_socket.bind((host, 0))
        listen_socket.listen(1)
        yield listen_socket.getsockname()[1]
    finally:
        listen_socket.close()


@contextlib.contextmanager
def _port_without_a_listener(host: str = "127.0.0.1") -> Iterator[int]:
    """Hold a port that is bound and not listening for the block's duration.

    The holder keeps the number from being handed to another process, which
    could start listening on a number that was only read and then released.
    """
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        holder.bind((host, 0))
        yield holder.getsockname()[1]
    finally:
        holder.close()


def test_a_port_whose_holder_is_not_found_is_not_said_to_be_another_users() -> None:
    with _port_without_a_listener() as port:
        with pytest.raises(RuntimeError, match="already in use") as refused:
            bind_listen_sockets(("127.0.0.1",), port=port)
    assert "could not be identified" in str(refused.value)
    assert "owned by another user" not in str(refused.value)


class TestPortOwner:
    def test_identifies_a_listener_held_by_our_fixture_process(self) -> None:
        with _owned_listener() as (port, owner_pid):
            occupant = port_owner("127.0.0.1", port)
        assert occupant is not None
        assert occupant.pid == owner_pid
        assert occupant.command

    def test_identifies_a_wildcard_listener_held_by_our_fixture_process(self) -> None:
        with _owned_listener(host=str(ipaddress.IPv4Address(0))) as (port, owner_pid):
            occupant = port_owner("127.0.0.1", port)
        assert occupant is not None
        assert occupant.pid == owner_pid

    def test_returns_none_for_a_port_nothing_listens_on(self) -> None:
        with _port_without_a_listener() as port:
            assert port_owner("127.0.0.1", port) is None

    def test_ignores_a_listener_on_a_different_port(self) -> None:
        with _listening_socket() as port, _port_without_a_listener() as other_port:
            assert other_port != port
            assert port_owner("127.0.0.1", other_port) is None

    def test_describe_contains_pid_and_command(self) -> None:
        occupant = PortOccupant(pid=4321, command="dashboard-server --port 8080")
        described = occupant.describe()
        assert "4321" in described
        assert "dashboard-server --port 8080" in described
