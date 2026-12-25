"""Behavior: a Runtime started by the desktop app does not outlive it.

The desktop app starts `perdura start` as its child, with a pipe on each of the
child's standard streams, and drains its output. A stand-in plays that parent
here, because the test process cannot kill itself and then look: it starts the
Runtime the way the desktop does, forwards the Runtime's output, and either is
killed with SIGKILL or exits without stopping its child. Either way the Runtime
must stop through its ordinary shutdown, which the host log records, and leave
nothing that troubles the desktop when it is opened again. While the desktop
lives, a Host that crashes is still started again.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import httpx
import psutil
import pytest
from anyio import to_thread
from anyio.abc import ByteReceiveStream, Process
from helpers.queued_inference import reserve_local_port
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.host_restart import HostRestartReason, read_host_restart
from perdura.infra.runtime.instance_lock import (
    instance_lock_path,
    read_instance_lock_holder,
)
from perdura.primitive.logging import HOST_LOG_RELATIVE_PATH

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("cli.public")

_READY_LINE = b"[api] resident ApplicationServices ready"
_SHUTDOWN_COMPLETE = "[api] shutdown complete"
_RESOURCES_RELEASED = "[api] host resources released"
_WAITING_LINE = b"waiting for the Host that is stopping"

# The stand-in desktop. Like the Tauri shell it gives the Runtime a pipe on
# stdin, stdout, and stderr, keeps the stdin pipe for its whole life, and drains
# the output. It reports the Runtime's pid first, then forwards the output, and
# returns normally -- without signalling its child -- when its own stdin closes.
_STAND_IN_DESKTOP = """
import json, os, subprocess, sys, threading

argv = json.loads(sys.argv[1])
runtime = subprocess.Popen(
    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
)
sys.stdout.write(f"{runtime.pid}\\n")
sys.stdout.flush()

def forward() -> None:
    for line in runtime.stdout:
        sys.stdout.buffer.write(line)
        sys.stdout.flush()
    # As the shell does, it hears that its Runtime ended: its output closes.
    runtime.wait()
    os.close(1)
    os.close(2)

threading.Thread(target=forward, daemon=True).start()
sys.stdin.buffer.read()
"""


class DesktopEnding(Enum):
    KILLED = "killed"
    EXITED = "exited"


def _runtime_argv(instance_dir: Path, port: int) -> list[str]:
    """The desktop's launch, run by this test's interpreter."""

    return [
        sys.executable,
        "-m",
        "perdura",
        "--instance",
        str(instance_dir),
        "start",
        "--port",
        str(port),
        "--no-open",
        "--stop-on-stdin-eof",
    ]


async def _read_until(
    stream: ByteReceiveStream, received: bytearray, line: bytes, *, times: int
) -> None:
    while received.count(line) < times:
        try:
            received.extend(await stream.receive())
        except anyio.EndOfStream:
            raise AssertionError(
                f"the Runtime ended before it wrote {line!r}; "
                f"output_tail={bytes(received[-4000:])!r}"
            ) from None


def _runtime_is_gone(pid: int, timeout: float) -> bool:
    try:
        psutil.Process(pid).wait(timeout=timeout)
    except psutil.NoSuchProcess:
        return True
    except psutil.TimeoutExpired:
        return False
    return True


def _end_what_the_test_started(*pids: int) -> None:
    for pid in pids:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


async def _end_desktop(desktop: Process, ending: DesktopEnding) -> None:
    if ending is DesktopEnding.KILLED:
        desktop.kill()
    elif desktop.stdin is not None:
        await desktop.stdin.aclose()
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await desktop.wait()


@dataclass
class _Desktop:
    """One stand-in desktop and the Runtime it started."""

    process: Process
    received: bytearray
    runtime_pid: int = 0

    async def wait_for(self, line: bytes, *, times: int = 1) -> None:
        assert self.process.stdout is not None
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await _read_until(self.process.stdout, self.received, b"\n", times=1)
            self.runtime_pid = int(bytes(self.received).split(b"\n", 1)[0])
            await _read_until(self.process.stdout, self.received, line, times=times)

    async def next_ready(self, *, starts: int = 1) -> None:
        await self.wait_for(_READY_LINE, times=starts)

    async def end(self, ending: DesktopEnding) -> None:
        await _end_desktop(self.process, ending)

    async def runtime_is_gone(self) -> bool:
        return await to_thread.run_sync(
            _runtime_is_gone, self.runtime_pid, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )


@asynccontextmanager
async def _open_desktop(instance_dir: Path, port: int) -> AsyncIterator[_Desktop]:
    process = await anyio.open_process(
        [
            sys.executable,
            "-c",
            _STAND_IN_DESKTOP,
            json.dumps(_runtime_argv(instance_dir, port)),
        ],
        env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(instance_dir)),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    desktop = _Desktop(process=process, received=bytearray())
    try:
        yield desktop
    finally:
        _end_what_the_test_started(
            *(pid for pid in (desktop.runtime_pid, process.pid) if pid)
        )
        await process.aclose()


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The embedded desktop receives only the fixed perdura start argv as JSON; the selector proved its exact runtime before this test.",
)
@pytest.mark.parametrize("ending", list(DesktopEnding), ids=lambda e: e.value)
async def test_the_runtime_stops_when_its_desktop_is_gone(
    tmp_path: Path, ending: DesktopEnding
) -> None:
    instance_dir = tmp_path / "instance"
    async with _open_desktop(instance_dir, reserve_local_port()) as desktop:
        await desktop.next_ready()
        await desktop.end(ending)
        assert await desktop.runtime_is_gone(), (
            f"the Runtime (pid {desktop.runtime_pid}) outlived its desktop "
            f"parent, which was {ending.value}"
        )

    host_log = (instance_dir / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    # One Host served and stopped: the supervisor started no other in its place.
    assert host_log.count(_SHUTDOWN_COMPLETE) == 1, host_log[-4000:]
    assert read_host_restart(instance_dir) is None
    assert _RESOURCES_RELEASED in host_log, host_log[-4000:]


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The embedded desktop receives only the fixed perdura start argv as JSON; the selector proved its exact runtime before this test.",
)
async def test_a_desktop_opened_again_after_its_death_gets_a_running_host(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / "instance"
    port = reserve_local_port()
    async with _open_desktop(instance_dir, port) as first:
        await first.next_ready()
        await first.end(DesktopEnding.KILLED)
        assert await first.runtime_is_gone()

    # The same Instance and port, as soon as the first Runtime is over.
    async with _open_desktop(instance_dir, port) as second:
        await second.next_ready()
        assert psutil.pid_exists(second.runtime_pid)
        assert read_host_restart(instance_dir) is None


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The embedded desktop receives only the fixed perdura start argv as JSON; the selector proved its exact runtime before this test.",
)
async def test_a_desktop_reopened_while_the_last_host_is_stopping_gets_a_new_one(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / "instance"
    port = reserve_local_port()
    async with _open_desktop(instance_dir, port) as first:
        await first.next_ready()
        [host] = psutil.Process(first.runtime_pid).children()
        await first.end(DesktopEnding.KILLED)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not (
                (holder := read_instance_lock_holder(instance_lock_path(instance_dir)))
                and holder.stopping
            ):
                await anyio.sleep(0.01)
        # A frozen Host keeps the Instance until the new start has found it.
        host.suspend()
        try:
            async with _open_desktop(instance_dir, port) as second:
                await second.wait_for(_WAITING_LINE)
                assert host.is_running()
                host.resume()
                await second.next_ready()
                assert read_host_restart(instance_dir) is None
        finally:
            with suppress(psutil.NoSuchProcess):
                host.resume()
        assert await first.runtime_is_gone()


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The embedded desktop receives only the fixed perdura start argv as JSON; the selector proved its exact runtime before this test.",
)
async def test_a_host_that_crashes_while_its_desktop_lives_is_started_again(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / "instance"
    async with _open_desktop(instance_dir, reserve_local_port()) as desktop:
        await desktop.next_ready()
        [host] = psutil.Process(desktop.runtime_pid).children()
        host.kill()
        await desktop.next_ready(starts=2)

        restart = read_host_restart(instance_dir)
        assert restart is not None
        assert restart.reason is HostRestartReason.HOST_ENDED
        assert restart.stopped_restarting_at is None
        await desktop.end(DesktopEnding.EXITED)
        assert await desktop.runtime_is_gone()


async def test_start_admits_plugins_with_a_long_temporary_directory(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    instance = tmp_path / "instance"
    port = reserve_local_port()
    with TemporaryDirectory(prefix="perdura-tmp-", dir="/tmp") as scratch:
        # Socket limits count bytes; a valid data path can exceed them even
        # when the interpreter's character-length fallback accepts it.
        temporary = Path(scratch).resolve() / ("é" * 24)
        temporary.mkdir()
        async with await anyio.open_process(
            _runtime_argv(instance, port),
            env=host_subprocess_environment(
                HOME=str(home),
                TMPDIR=str(temporary),
                PERDURA_INSTANCE_DIR=str(instance),
            ),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as runtime:
            try:
                assert runtime.stdout is not None
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await _read_until(runtime.stdout, bytearray(), _READY_LINE, times=1)
                token = InstanceApiToken(instance).read()
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}",
                    headers={"Authorization": f"Bearer {token}"},
                    trust_env=False,
                ) as client:
                    catalog = await client.get("/ui-api/v1/plugins/catalog")
                assert catalog.status_code == 200, catalog.text
                assert {"openai-codex-provider", "claude-code-provider"} <= {
                    package["name"] for package in catalog.json()["packages"]
                }
            finally:
                if runtime.returncode is None:
                    runtime.terminate()
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await runtime.wait()
