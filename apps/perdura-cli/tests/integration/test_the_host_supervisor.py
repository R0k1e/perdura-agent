"""`perdura start`'s supervisor restarts a Host that asks, and only then.

A stand-in Host child records each start and ends with the status the case
needs, so restart pacing and stop handling are observed without a real Host.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from itertools import pairwise
from pathlib import Path
from typing import TextIO

import anyio
import portalocker
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura.cli.host_supervisor import (
    HostLaunch,
    HostRestartPolicy,
    SupervisionEnd,
    supervise_host,
)
from perdura.infra.runtime.host_restart import HOST_RESTART_EXIT_STATUS
from perdura.infra.runtime.instance_lock import InstanceLock, InstanceLockHolder

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

# Each stand-in records its launch (argv[2]) and reports ready on argv[3].

# Ends with the restart status until it has been started `argv[4]` times, and
# with 0 after that.
_ASKING_HOST = (
    """
import os
import sys
from pathlib import Path

launches = Path(sys.argv[1])
with launches.open("a", encoding="utf-8") as stream:
    stream.write(sys.argv[2] + "\\n")
os.write(int(sys.argv[3]), b"ready")
started = len(launches.read_text(encoding="utf-8").split())
"""
    + f"sys.exit({HOST_RESTART_EXIT_STATUS} if started <= int(sys.argv[4]) else 0)\n"
)

# Dies by SIGKILL, as an out-of-memory kill ends it.
_KILLED_HOST = """
import os
import signal
import sys
from pathlib import Path

with Path(sys.argv[1]).open("a", encoding="utf-8") as stream:
    stream.write(sys.argv[2] + "\\n")
os.write(int(sys.argv[3]), b"ready")
os.kill(os.getpid(), signal.SIGKILL)
"""

# Waits for SIGTERM, then asks to be restarted anyway.
_STOPPABLE_HOST = (
    """
import os
import signal
import sys
from pathlib import Path

signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
with Path(sys.argv[1]).open("a", encoding="utf-8") as stream:
    stream.write(sys.argv[2] + "\\n")
os.write(int(sys.argv[3]), b"ready")
signal.sigwait({signal.SIGTERM})
"""
    + f"sys.exit({HOST_RESTART_EXIT_STATUS})\n"
)

_SUPERVISOR = """
import json
import sys

from perdura.cli.host_supervisor import supervise_host

child = json.loads(sys.argv[1])
supervised = supervise_host(
    lambda launch, ready: [*child, launch.value, str(ready)], hand_on_stdin=False
)
print(json.dumps({"end": supervised.end.value, "restarts": supervised.restarts}))
sys.exit(supervised.exit_status)
"""

_STALLED_HOST = """
import os
import signal
import sys
from pathlib import Path

signal.signal(signal.SIGTERM, signal.SIG_IGN)
if sys.argv[2] == "ready":
    os.write(int(sys.argv[4]), b"ready")
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
signal.pause()
"""

_STALL_SUPERVISOR = """
import json
import sys

from perdura.cli import host_supervisor

host_supervisor.HOST_STOP_DEADLINE_SECONDS = 0.5
child = json.loads(sys.argv[1])
result = host_supervisor.supervise_host(
    lambda launch, ready: [*child, launch.value, str(ready)],
    hand_on_stdin=True,
)
print(json.dumps({"end": result.end.value, "restarts": result.restarts}))
sys.exit(result.exit_status)
"""

# Fails before it is ready, as a Host whose port is held does.
_UNSTARTABLE_HOST = """
import sys
from pathlib import Path

with Path(sys.argv[1]).open("a", encoding="utf-8") as stream:
    stream.write(sys.argv[2] + "\\n")
sys.exit(1)
"""

# Runs the Host's own lifespan and dies the moment its ready line is written.
_KILLED_ON_ITS_READY_LINE = """
import os
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from loguru import logger
from perdura.api.http.host.lifespan import host_http_lifespan
from starlette.applications import Starlette

with Path(sys.argv[1]).open("a", encoding="utf-8") as stream:
    stream.write(sys.argv[2] + "\\n")

def kill_on_ready(line):
    if "resident ApplicationServices ready" in line:
        os.kill(os.getpid(), signal.SIGKILL)

logger.remove()
logger.add(kill_on_ready)

@asynccontextmanager
async def opened():
    yield object()

async def serve():
    async with host_http_lifespan(
        Starlette(),
        open_server_state=opened,
        on_ready=lambda: os.write(int(sys.argv[3]), b"ready"),
    ):
        raise AssertionError("the ready line did not end this Host")

anyio.run(serve)
"""


def _launches(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").split() if path.exists() else []


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The stand-in Host child is this interpreter running a fixed script that only appends to a test-owned file and exits.",
)
def test_a_host_that_keeps_asking_soon_after_start_backs_off_then_stops(
    tmp_path: Path,
) -> None:
    launches = tmp_path / "launches"
    pauses: list[float] = []

    def pause(seconds: float) -> bool:
        pauses.append(seconds)
        return False

    supervised = supervise_host(
        lambda launch, ready: [
            sys.executable,
            "-c",
            _ASKING_HOST,
            str(launches),
            launch.value,
            str(ready),
            "100",
        ],
        hand_on_stdin=False,
        policy=HostRestartPolicy(quick_restart_limit=3),
        pause=pause,
    )

    assert supervised.end is SupervisionEnd.RESTART_LOOP
    assert supervised.exit_status != 0
    assert supervised.restarts == 3
    assert _launches(launches) == [
        HostLaunch.INITIAL.value,
        *[HostLaunch.RESTART.value] * 3,
    ]
    assert len(pauses) == 3
    assert all(earlier < later for earlier, later in pairwise(pauses))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The stand-in Host child is this interpreter running a fixed script that only appends to a test-owned file and kills itself.",
)
def test_a_host_killed_by_a_signal_is_restarted_with_backoff_then_stops(
    tmp_path: Path,
) -> None:
    launches = tmp_path / "launches"
    pauses: list[float] = []
    deaths: list[int] = []

    def pause(seconds: float) -> bool:
        pauses.append(seconds)
        return False

    supervised = supervise_host(
        lambda launch, ready: [
            sys.executable,
            "-c",
            _KILLED_HOST,
            str(launches),
            launch.value,
            str(ready),
        ],
        hand_on_stdin=False,
        policy=HostRestartPolicy(quick_restart_limit=2),
        pause=pause,
        on_host_died=deaths.append,
    )

    assert supervised.end is SupervisionEnd.RESTART_LOOP
    assert supervised.restarts == 2
    assert _launches(launches) == [
        HostLaunch.INITIAL.value,
        *[HostLaunch.RESTART.value] * 2,
    ]
    assert deaths == [-signal.SIGKILL] * 3
    assert len(pauses) == 2
    assert all(earlier < later for earlier, later in pairwise(pauses))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The stand-in Host child is this interpreter running a fixed script that only appends to a test-owned file and kills itself.",
)
def test_a_host_killed_on_its_ready_line_had_become_ready(tmp_path: Path) -> None:
    """Whoever reads the ready line may rely on a restart from then on."""

    launches = tmp_path / "launches"

    supervised = supervise_host(
        lambda launch, ready: [
            sys.executable,
            "-c",
            _KILLED_ON_ITS_READY_LINE,
            str(launches),
            launch.value,
            str(ready),
        ],
        hand_on_stdin=False,
        policy=HostRestartPolicy(quick_restart_limit=1),
        pause=lambda _seconds: False,
    )

    assert supervised.exit_status == 128 + signal.SIGKILL
    assert supervised.end is SupervisionEnd.RESTART_LOOP
    assert _launches(launches) == [HostLaunch.INITIAL.value, HostLaunch.RESTART.value]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The stand-in Host child is this interpreter running a fixed script that only appends to a test-owned file and exits.",
)
def test_a_host_that_ran_long_enough_restarts_at_once_and_its_end_is_kept(
    tmp_path: Path,
) -> None:
    launches = tmp_path / "launches"
    pauses: list[float] = []

    def pause(seconds: float) -> bool:
        pauses.append(seconds)
        return False

    supervised = supervise_host(
        lambda launch, ready: [
            sys.executable,
            "-c",
            _ASKING_HOST,
            str(launches),
            launch.value,
            str(ready),
            "2",
        ],
        hand_on_stdin=False,
        # Every run counts as long enough.
        policy=HostRestartPolicy(quick_run_seconds=0.0, quick_restart_limit=0),
        pause=pause,
    )

    assert supervised.end is SupervisionEnd.HOST_STOPPED
    assert supervised.exit_status == 0
    assert supervised.restarts == 2
    assert pauses == [0.0, 0.0]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The supervisor and its stand-in Host child are this interpreter running fixed scripts over a test-owned file.",
)
@pytest.mark.anyio
async def test_sigterm_stops_the_host_and_does_not_start_another(
    tmp_path: Path,
) -> None:
    launches = tmp_path / "launches"
    child = [sys.executable, "-c", _STOPPABLE_HOST, str(launches)]
    async with await anyio.open_process(
        [sys.executable, "-c", _SUPERVISOR, json.dumps(child)],
        env=host_subprocess_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as supervisor:
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not _launches(launches):
                    await anyio.sleep(0.05)
            os.kill(supervisor.pid, signal.SIGTERM)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await supervisor.wait()
            assert supervisor.stdout is not None
            ended = json.loads(await supervisor.stdout.receive())
        finally:
            if supervisor.returncode is None:
                supervisor.kill()
                await supervisor.wait()

    assert supervisor.returncode == 0
    assert ended == {"end": SupervisionEnd.STOPPED.value, "restarts": 0}
    assert _launches(launches) == [HostLaunch.INITIAL.value]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A supervisor and its stand-in child use a test-owned PID file and a private pipe.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("readiness", ["starting", "ready"])
@pytest.mark.parametrize("stop", ["signal", "eof"])
async def test_a_stalled_host_is_reaped_after_a_stop(
    tmp_path: Path, readiness: str, stop: str
) -> None:
    pid_file = tmp_path / "child"
    child = [sys.executable, "-c", _STALLED_HOST, str(pid_file), readiness]
    async with await anyio.open_process(
        [sys.executable, "-c", _STALL_SUPERVISOR, json.dumps(child)],
        env=host_subprocess_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as supervisor:
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not pid_file.exists() or not pid_file.read_text(encoding="utf-8"):
                    await anyio.sleep(0.05)
                pid = int(pid_file.read_text(encoding="utf-8"))
                assert supervisor.stdin is not None
                await supervisor.stdin.send(b"still connected")
                if stop == "signal":
                    os.kill(supervisor.pid, signal.SIGTERM)
                else:
                    # Close the writer after the supervisor has entered its
                    # wait with unread data still in the pipe.
                    await anyio.sleep(0.1)
                    await supervisor.stdin.aclose()
                assert await supervisor.wait() == 128 + signal.SIGKILL
                assert supervisor.stdout is not None
                assert json.loads(await supervisor.stdout.receive()) == {
                    "end": SupervisionEnd.STOPPED.value,
                    "restarts": 0,
                }
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
        finally:
            if supervisor.returncode is None:
                supervisor.kill()
                await supervisor.wait()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The stand-in Host child is this interpreter running a fixed script that only appends to a test-owned file and exits.",
)
def test_a_host_that_fails_before_it_is_ready_is_not_started_again(
    tmp_path: Path,
) -> None:
    launches = tmp_path / "launches"
    deaths: list[int] = []

    def pause(seconds: float) -> bool:
        raise AssertionError(f"a start failure waited {seconds}s to restart")

    supervised = supervise_host(
        lambda launch, ready: [
            sys.executable,
            "-c",
            _UNSTARTABLE_HOST,
            str(launches),
            launch.value,
            str(ready),
        ],
        hand_on_stdin=False,
        pause=pause,
        on_host_died=deaths.append,
    )

    assert supervised.end is SupervisionEnd.STARTUP_FAILED
    assert supervised.exit_status == 1
    assert supervised.restarts == 0
    assert _launches(launches) == [HostLaunch.INITIAL.value]
    assert deaths == []


# Takes the Instance lock as a Host does, says when the lock was refused, and
# reports ready once it owns the lock.
_STARTS_WITH_THE_LOCK = """
import os
import sys
from pathlib import Path

import portalocker
from perdura.infra.runtime.instance_lock import InstanceLock, InstanceLockHolder

lock = portalocker.lock

def report_refusal(stream, flags):
    try:
        lock(stream, flags)
    except portalocker.LockException:
        Path(sys.argv[2]).touch()
        raise

portalocker.lock = report_refusal
holder = InstanceLockHolder(pid=os.getpid(), started_at=1.0, runtime_id="host")
with InstanceLock(path=Path(sys.argv[1]), holder=holder):
    os.write(int(sys.argv[3]), b"ready")
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The stand-in Host child is this interpreter running a fixed script that only locks and touches test-owned files.",
)
def test_a_host_that_starts_during_a_status_query_becomes_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path, refused = tmp_path / "instance.lock", tmp_path / "refused"
    with InstanceLock(
        path=lock_path,
        holder=InstanceLockHolder(pid=1, started_at=1.0, runtime_id="stopped"),
    ):
        pass
    observing = threading.Event()
    unlock = portalocker.unlock

    def unlock_after_the_refusal(stream: TextIO) -> None:
        observing.set()
        deadline = time.monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
        while not refused.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        unlock(stream)

    monkeypatch.setattr(portalocker, "unlock", unlock_after_the_refusal)
    query = threading.Thread(target=InstanceLock.observe, args=(lock_path,))
    query.start()
    assert observing.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)

    supervised = supervise_host(
        lambda _launch, ready: [
            sys.executable,
            "-c",
            _STARTS_WITH_THE_LOCK,
            str(lock_path),
            str(refused),
            str(ready),
        ],
        hand_on_stdin=False,
    )
    refused.touch()
    query.join()

    assert supervised.end is not SupervisionEnd.STARTUP_FAILED
    assert supervised.exit_status == 0
