"""No test process leaves this machine, whatever asks for it.

192.0.2.1 and `.invalid` are reserved, so no attempt here could arrive.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
import requests
from helpers.subprocess_environment import (
    host_subprocess_environment,
    subprocess_environment,
)
from refuse_outside import ALLOWED_ENV, RECORD_ENV, OutsideReached, take_attempts

_OUTSIDE = "192.0.2.1"
_NAME = "outside.invalid"


def _as_one_integer(address: str) -> str:
    """The same IPv4 address in the other spelling a resolver accepts."""

    return str(int.from_bytes(socket.inet_aton(address)))


@pytest.fixture
def attempts() -> Iterator[Callable[[], list[dict[str, object]]]]:
    """Take what this test attempts on purpose, so that it does not fail for it."""

    record = Path(os.environ[RECORD_ENV])
    yield lambda: take_attempts(record)


def _connects() -> None:
    socket.create_connection((_OUTSIDE, 443), timeout=1)


def _sends_a_datagram() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.sendto(b"x", (_OUTSIDE, 53))


def _connects_to_an_integer() -> None:
    socket.create_connection((_as_one_integer(_OUTSIDE), 443), timeout=1)


def _connects_to_an_integer_without_a_lookup() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as opened:
        opened.settimeout(1)
        opened.connect((_as_one_integer(_OUTSIDE), 443))


def _sends_a_datagram_to_an_integer() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.sendto(b"x", (_as_one_integer(_OUTSIDE), 53))


def _looks_a_name_up() -> None:
    socket.getaddrinfo(_NAME, 443)


def _looks_a_name_up_as_bytes() -> None:
    socket.getaddrinfo(_NAME.encode(), 443)


def _asks_with_requests() -> None:
    requests.post(f"http://{_OUTSIDE}/", json={}, timeout=1)


def _asks_with_httpx() -> None:
    httpx.get(f"http://{_NAME}/", timeout=1)


def _asks_an_event_loop() -> None:
    async def connect() -> None:
        await asyncio.open_connection(_OUTSIDE, 443)

    asyncio.run(connect())


@pytest.mark.parametrize(
    ("attempt", "address"),
    [
        (_connects, f"{_OUTSIDE}:443"),
        (_sends_a_datagram, f"{_OUTSIDE}:53"),
        (_connects_to_an_integer, f"{_OUTSIDE}:443"),
        (_connects_to_an_integer_without_a_lookup, f"{_OUTSIDE}:443"),
        (_sends_a_datagram_to_an_integer, f"{_OUTSIDE}:53"),
        (_looks_a_name_up, f"{_NAME}:443"),
        (_looks_a_name_up_as_bytes, f"{_NAME}:443"),
        (_asks_with_requests, f"{_OUTSIDE}:80"),
        (_asks_with_httpx, f"{_NAME}:80"),
        (_asks_an_event_loop, f"{_OUTSIDE}:443"),
    ],
)
def test_an_attempt_is_refused_and_told(
    attempts, request: pytest.FixtureRequest, attempt, address: str
) -> None:
    with pytest.raises((OutsideReached, requests.ConnectionError, httpx.ConnectError)):
        attempt()

    told = attempts()
    assert {item["address"] for item in told} == {address}
    assert all(request.node.name in str(item["test"]) for item in told)


@pytest.mark.parametrize("stated", [False, True], ids=["inherited", "for-a-host"])
def test_a_python_process_a_test_starts_is_held_too(attempts, stated: bool) -> None:
    ended = subprocess.run(  # noqa: S603
        (
            sys.executable,
            "-c",
            f"import socket; socket.create_connection(({_OUTSIDE!r}, 443), 1)",
        ),
        env=host_subprocess_environment() if stated else None,
        capture_output=True,
        text=True,
        check=False,
    )

    assert "a test may not go outside this machine" in ended.stderr
    assert [item["address"] for item in attempts()] == [f"{_OUTSIDE}:443"]


def test_this_machine_stays_within_reach(attempts) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        for host in ("127.0.0.1", _as_one_integer("127.0.0.1"), "localhost"):
            socket.create_connection((host, port)).close()
            # Event loop libraries state the name as bytes.
            assert socket.getaddrinfo(host.encode(), port)
    assert attempts() == []


_THREE_TESTS = f"""
import contextlib, os, socket
import pytest

def attempt():
    with contextlib.suppress(OSError):
        socket.create_connection(({_OUTSIDE!r}, 443), 1)

@pytest.fixture
def ends_outside():
    yield
    attempt()

def test_handles_the_refusal():
    attempt()

def test_attempts_it_while_it_ends(ends_outside):
    pass

@pytest.mark.network
def test_says_so():
    assert os.environ[{ALLOWED_ENV!r}] == "1"
"""


def test_a_handled_refusal_fails_its_test_and_a_marker_lifts_it(tmp_path: Path) -> None:
    written = tmp_path / "test_written.py"
    written.write_text(_THREE_TESTS, encoding="utf-8")

    ended = subprocess.run(  # noqa: S603
        (
            *(sys.executable, "-m", "pytest", "-p", "conftest", "-o", "addopts="),
            "-rA",
            *("--basetemp", str(tmp_path / "base"), str(written)),
        ),
        cwd=Path(__file__).parents[5],
        # A local run leaves the marked tests to CI; this one is about them.
        env=subprocess_environment(PERDURA_LOCAL_TEST_POLICY="0"),
        capture_output=True,
        text=True,
        check=False,
    )

    failed = {line for line in ended.stdout.splitlines() if line.startswith("ERROR ")}
    assert {line.partition("::")[2].split()[0] for line in failed} == {
        "test_handles_the_refusal",
        "test_attempts_it_while_it_ends",
    }, ended.stdout + ended.stderr
    assert ended.stdout.count(f'"address": "{_OUTSIDE}:443"') >= 2
    passed = {line for line in ended.stdout.splitlines() if line.startswith("PASSED ")}
    assert "test_says_so" in {line.partition("::")[2] for line in passed}
