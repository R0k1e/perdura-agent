"""A starter never becomes a second Host, and a test Host never reaches 8420."""

from __future__ import annotations

import contextlib
import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import anyio
import pytest
from helpers.subprocess_environment import host_subprocess_environment
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
    read_instance_lock_holder,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("cli.public")


@pytest.fixture
def hanging_up_origin() -> Iterator[str]:
    """An origin that accepts each connection and closes it unanswered."""

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    stopped = threading.Event()

    def hang_up() -> None:
        while not stopped.is_set():
            try:
                connection, _address = listener.accept()
            except OSError:
                return
            connection.close()

    thread = threading.Thread(target=hang_up, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        stopped.set()
        # Closing alone does not wake a blocked accept() on Linux; shutting the
        # listener down does, and where it is refused the close already wakes it.
        with contextlib.suppress(OSError):
            listener.shutdown(socket.SHUT_RDWR)
        listener.close()
        thread.join()


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The command parameter selects only start or dashboard from the fixed refusal cases; the local selector has proved the exact runtime before this subprocess.",
)
@pytest.mark.parametrize("command", ["start", "dashboard"])
async def test_an_unanswering_holder_is_named_and_no_host_starts(
    tmp_path: Path, hanging_up_origin: str, command: str
) -> None:
    instance = tmp_path / "instance"
    InstanceApiToken(instance).ensure()
    lock_path = instance_lock_path(instance)
    holder = InstanceLockHolder(
        pid=os.getpid(),
        started_at=time.time(),
        runtime_id="unanswering-holder",
        listen_origin=hanging_up_origin,
    )
    with InstanceLock(path=lock_path, holder=holder):
        completed = await anyio.run_process(
            [
                sys.executable,
                "-m",
                "perdura",
                "--instance",
                str(instance),
                command,
                "--no-open",
            ],
            env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(instance)),
            check=False,
        )
        assert read_instance_lock_holder(lock_path) == holder

    assert completed.returncode != 0
    error_lines = completed.stderr.decode().strip().splitlines()
    assert len(error_lines) == 1, completed.stderr.decode()
    assert str(holder.pid) in error_lines[0]
    assert hanging_up_origin in error_lines[0]


async def test_a_test_host_without_a_chosen_port_cannot_bind_one(
    tmp_path: Path, held_dashboard_port: int
) -> None:
    instance = tmp_path / "instance"
    environment = host_subprocess_environment(PERDURA_INSTANCE_DIR=str(instance))

    completed = await anyio.run_process(
        [
            sys.executable,
            "-m",
            "perdura",
            "--instance",
            str(instance),
            "start",
            "--no-open",
        ],
        env=environment,
        check=False,
    )

    assert completed.returncode != 0
    assert f"127.0.0.1:{held_dashboard_port}" in completed.stderr.decode()
    assert read_instance_lock_holder(instance_lock_path(instance)) is None
