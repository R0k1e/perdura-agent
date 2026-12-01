"""Behavior: nothing the broker started outlives the Host or the broker.

Every managed child leads its own session, so its descendants share its
process group and are out of reach of a signal aimed at the broker's. Each case
starts a real child that has a grandchild in its group, takes one owner away the
way a crash or a killed test run does, and then asks the process table.

The Host is a disposable subprocess in the cases that kill it, because the test
process cannot kill itself and then look.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import anyio
import perdura.abi
import perdura.infra.process
import psutil
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import ProcessMode, SandboxProfile
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker, ProcessBrokerLost
from perdura.infra.process.protocol import ManagedProcessKind, ProcessStreamMode
from perdura.infra.runtime.sandbox.process_launch import resolve_python_runtime_ro_paths
from perdura.infra.runtime.sandbox.subprocess_launcher import (
    SandboxSubprocessKind,
    build_isolated_subprocess_cmd,
)
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.primitive.identities import ContextId, RunId

# A child with a grandchild in its own process group. It reports the
# grandchild's pid, which is the process an owner that signals only the child's
# pid leaves behind.
_CHILD_WITH_GRANDCHILD = ("/bin/sh", "-c", "sleep 600 & echo $!; wait")

# The first thing the Task sandbox bootstrap does, then nothing: whether this
# process outlives its parent is decided by that one call.
_ARMED_BOOTSTRAP = """
import os, time
from perdura.infra.runtime.sandbox.patches import install_pdeathsig
install_pdeathsig()
print(os.getpid(), flush=True)
time.sleep(600)
"""

# A disposable Host: it opens a broker, starts one child through it, reports
# who is who, and then waits to be killed.
_HOST = """
import asyncio, json, os, sys
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.process.protocol import ManagedProcessKind, ProcessStreamMode

async def main() -> None:
    async with ProcessBroker.running() as broker:
        child = await broker.spawn(
            json.loads(sys.argv[1]),
            process_kind=ManagedProcessKind.PROBE,
            cwd=None,
            env=dict(os.environ),
            stdin=ProcessStreamMode.DEVNULL,
            stdout=ProcessStreamMode.PIPE,
            stderr=ProcessStreamMode.PIPE,
            new_session=True,
            inherited_descriptors=(),
        )
        line = await child.stdout.readline()
        if not line:
            diagnostic = await child.stderr.read()
            raise RuntimeError(f"owned bootstrap exited before its PID: {diagnostic!r}")
        watched = int(line)
        print(json.dumps({"broker": broker.pid, "child": child.pid, "watched": watched}), flush=True)
        await asyncio.sleep(3600)

asyncio.run(main())
"""


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def _survivors_after_bound(pids: tuple[int, ...]) -> tuple[int, ...]:
    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while any(_alive(pid) for pid in pids):
            await anyio.sleep(0.1)
    return tuple(pid for pid in pids if _alive(pid))


def _end_what_the_test_started(*pids: int) -> None:
    for pid in pids:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


async def _spawn_child_with_grandchild(broker: ProcessBroker) -> tuple[int, int]:
    child = await broker.spawn(
        _CHILD_WITH_GRANDCHILD,
        process_kind=ManagedProcessKind.PROBE,
        cwd=None,
        env=subprocess_environment(),
        stdin=ProcessStreamMode.DEVNULL,
        stdout=ProcessStreamMode.PIPE,
        stderr=ProcessStreamMode.DEVNULL,
        new_session=True,
        inherited_descriptors=(),
    )
    assert child.stdout is not None
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        grandchild = int(await child.stdout.readline())
    return child.pid, grandchild


@pytest.mark.asyncio
async def test_an_orderly_broker_stop_ends_every_child_group() -> None:
    async with ProcessBroker.running() as broker:
        child, grandchild = await _spawn_child_with_grandchild(broker)
    try:
        assert await _survivors_after_bound((child, grandchild)) == ()
    finally:
        _end_what_the_test_started(child, grandchild)


@pytest.mark.asyncio
async def test_a_lost_broker_leaves_no_child_group_behind() -> None:
    async with ProcessBroker.running() as broker:
        child, grandchild = await _spawn_child_with_grandchild(broker)
        try:
            await broker.kill_for_test()
            with pytest.raises(ProcessBrokerLost):
                await _spawn_child_with_grandchild(broker)
            assert await _survivors_after_bound((child, grandchild)) == ()
        finally:
            _end_what_the_test_started(child, grandchild)


@asynccontextmanager
async def _disposable_host(
    argv: tuple[str, ...], log: Path
) -> AsyncIterator[dict[str, int]]:
    """Start a Host that owns one child, and end everything it started.

    Its stderr goes to a file rather than a pipe: nothing reads a pipe here
    after the first line, and a Host that logs more than a pipe holds would
    never be seen to exit.
    """

    with log.open("wb") as log_sink:
        host = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _HOST,
            json.dumps(list(argv)),
            env=subprocess_environment(),
            stdout=asyncio.subprocess.PIPE,
            stderr=log_sink,
        )
    assert host.stdout is not None
    started: dict[str, int] = {}
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            line = await host.stdout.readline()
        if not line:
            raise AssertionError(
                "the disposable Host did not start; "
                f"stderr={log.read_bytes()[-2048:]!r}"
            )
        started = {"host": host.pid, **json.loads(line)}
        yield started
    finally:
        _end_what_the_test_started(
            *(
                started.get(name, 0)
                for name in ("watched", "child", "broker")
                if started.get(name)
            ),
        )
        with suppress(ProcessLookupError):
            host.kill()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await host.wait()


@pytest.mark.asyncio
async def test_a_host_that_dies_takes_every_child_group_with_it(
    tmp_path: Path,
) -> None:
    async with _disposable_host(
        _CHILD_WITH_GRANDCHILD, tmp_path / "host.stderr"
    ) as started:
        os.kill(started["host"], signal.SIGKILL)

        survivors = await _survivors_after_bound(
            (started["broker"], started["child"], started["watched"])
        )

    assert survivors == ()


_sandbox_exec = shutil.which("sandbox-exec")


@pytest.mark.asyncio
@pytest.mark.skipif(
    platform.system() != "Darwin" or _sandbox_exec is None,
    reason="the platform without PR_SET_PDEATHSIG is the one this case is about",
)
async def test_a_confined_bootstrap_dies_when_its_host_and_broker_die_together(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The one death the Host cannot clean up after: its own, with the broker's.

    The child runs under the Seatbelt profile the bootstrap runs under, so the
    parent-death watch it arms is armed from where the real one is.
    """

    assert _sandbox_exec is not None
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    perdura_source = Path(perdura.infra.process.__file__).resolve().parents[3]
    abi_source = Path(perdura.abi.__file__).resolve().parents[2]
    command = build_isolated_subprocess_cmd(
        kind=SandboxSubprocessKind.BOOTSTRAP,
        base_cmd=(sys.executable, "-c", _ARMED_BOOTSTRAP),
        workdir=workdir,
        runtime_identity=derive_run_runtime_identity(
            ContextId("context-managed-child"), RunId("run-dies-with-owner"), 1
        ),
        process_boundary=ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.SEATBELT,
            executable=Path(_sandbox_exec),
            guarantees=(
                ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
                ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
                ProcessBoundaryGuarantee.RESOURCE_LIMITS,
                ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
                ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
                ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
                ProcessBoundaryGuarantee.NETWORK_ISOLATION,
            ),
        ),
        sandbox_profile=SandboxProfile(
            profile_id="dies-with-its-owner",
            file_read_roots=(str(workdir),),
            file_write_roots=(str(workdir),),
            process_mode=ProcessMode.DENY,
        ),
        extra_ro_paths=(
            *(str(path) for path in runtime_paths),
            str(perdura_source),
            str(abi_source),
        ),
    )

    async with _disposable_host(tuple(command), tmp_path / "host.stderr") as started:
        os.kill(started["broker"], signal.SIGKILL)
        os.kill(started["host"], signal.SIGKILL)

        survivors = await _survivors_after_bound((started["watched"],))

    assert survivors == ()


pytestmark = pytest.mark.contract_family("runtime.shell")
