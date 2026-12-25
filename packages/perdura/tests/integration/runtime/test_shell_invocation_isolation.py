"""One invocation's deadline, cancel and teardown touch only that invocation.

Every test runs a real bash through the real process broker. Nothing here
stands in for the shell.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import psutil
import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.shell_runtime import (
    ShellCancelOutcome,
    ShellRunningAs,
    ShellSessionEndedItself,
)
from perdura.abi.tool.results import ShellStream
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.process.process_liveness import (
    capture_process_identity,
    process_identity_still_alive,
)
from perdura.infra.runtime.sandbox.shell import PersistentShell, ShellInvocation

pytestmark = pytest.mark.contract_family("runtime.shell")


class _ReleaseGate:
    def __init__(self, path: Path) -> None:
        self.path = path
        os.mkfifo(path)
        self._fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    @property
    def wait_command(self) -> str:
        return f"read -r release < {shlex.quote(str(self.path))}"

    def release(self) -> None:
        os.write(self._fd, b"release\n")

    def close(self) -> None:
        os.close(self._fd)


@asynccontextmanager
async def _release_gate(path: Path) -> AsyncIterator[_ReleaseGate]:
    gate = _ReleaseGate(path)
    try:
        yield gate
    finally:
        gate.close()


@pytest.mark.anyio
async def test_cancelled_session_close_is_joined_before_it_reports_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pump_stopping = asyncio.Event()
    release_pump = asyncio.Event()
    readers: set[asyncio.StreamReader] = set()
    original_spawn = ProcessRegistry.spawn
    original_read = asyncio.StreamReader.read

    async def spawn(registry, *args, **kwargs):
        process = await original_spawn(registry, *args, **kwargs)
        for reader in (process.stdout, process.stderr):
            if reader is not None:
                readers.add(reader)
        return process

    async def read(reader: asyncio.StreamReader, count: int = -1) -> bytes:
        try:
            chunk = await original_read(reader, count)
        except asyncio.CancelledError:
            if reader in readers:
                pump_stopping.set()
                await release_pump.wait()
            raise
        if reader in readers and not chunk:
            pump_stopping.set()
            await release_pump.wait()
        return chunk

    monkeypatch.setattr(ProcessRegistry, "spawn", spawn)
    monkeypatch.setattr(asyncio.StreamReader, "read", read)
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        shell = PersistentShell(
            host_environment=real_host_execution_snapshot(),
            host_execution=HostExecutionPolicy(),
            registry=registry,
            task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        )
        shell.start(str(tmp_path))
        invocation = await shell.spawn(("sleep", "600"), None)
        first_close = asyncio.create_task(shell.stop())
        second_close: asyncio.Task[None] | None = None
        try:
            async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await pump_stopping.wait()
            first_close.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first_close

            second_started = asyncio.Event()

            async def join_close() -> None:
                second_started.set()
                await shell.stop()

            second_close = asyncio.create_task(join_close())
            await second_started.wait()
            assert not second_close.done(), (
                "close reported release before its pump joined"
            )
            release_pump.set()
            async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await second_close
                with pytest.raises(RuntimeError, match="shell session closed"):
                    await invocation.result()
            assert registry.live_identities() == ()
        finally:
            release_pump.set()
            await asyncio.gather(first_close, return_exceptions=True)
            if second_close is not None:
                await asyncio.gather(second_close, return_exceptions=True)
            await shell.stop()
            await registry.shutdown_all()


@asynccontextmanager
async def _session_in_this_test(tmp_path: Path) -> AsyncIterator[PersistentShell]:
    """A session whose process broker runs on the loop of the test that uses it."""

    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        session = PersistentShell(
            host_environment=real_host_execution_snapshot(),
            host_execution=HostExecutionPolicy(),
            registry=registry,
            task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        )
        session.start(str(tmp_path))
        try:
            yield session
        finally:
            await session.stop()
            await registry.shutdown_all()


@pytest.mark.anyio
async def test_session_close_joins_an_accepted_start_before_releasing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    starting = asyncio.Event()
    release_start = asyncio.Event()
    original_start = ProcessRegistry.spawn

    async def held_start(registry, *args, **kwargs):
        starting.set()
        await release_start.wait()
        return await original_start(registry, *args, **kwargs)

    monkeypatch.setattr(ProcessRegistry, "spawn", held_start)
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        shell = PersistentShell(
            host_environment=real_host_execution_snapshot(),
            host_execution=HostExecutionPolicy(),
            registry=registry,
            task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        )
        shell.start(str(tmp_path))
        spawn = asyncio.create_task(shell.spawn(("sleep", "600"), None))
        await starting.wait()
        closing_started = asyncio.Event()

        async def close() -> None:
            closing_started.set()
            await shell.stop()

        closing = asyncio.create_task(close())
        try:
            await closing_started.wait()
            assert not closing.done(), (
                "close released a session with a spawn still accepted"
            )
            release_start.set()
            async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                with pytest.raises(RuntimeError, match="shell session closed"):
                    await spawn
                await closing
            assert registry.live_identities() == ()
        finally:
            release_start.set()
            await asyncio.gather(spawn, closing, return_exceptions=True)
            await shell.stop()
            await registry.shutdown_all()


async def _read_pid(path: Path) -> int:
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not path.exists() or not path.read_text().strip():
            await asyncio.sleep(0.05)
    return int(path.read_text())


async def _run(shell: PersistentShell, *command: str) -> str:
    result = await asyncio.wait_for(
        shell.execute(command, None), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    return result.stdout


async def _started(invocation: ShellInvocation) -> ShellRunningAs:
    """Where the invocation is once bash has begun it."""

    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while invocation.running_as is ShellRunningAs.NOT_STARTED:
            await asyncio.sleep(0.01)
    running_as = invocation.running_as
    assert running_as is not None
    return running_as


async def _nothing_runs_under(shell: PersistentShell) -> None:
    """The session's bash is left with no process of any invocation."""

    session_pid = int(await _run(shell, "bash", "-c", "echo $PPID"))
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while psutil.Process(session_pid).children(recursive=True):
            await asyncio.sleep(0.05)


def _expired_stdout(error: subprocess.TimeoutExpired) -> str:
    output = error.output
    if output is None:
        return ""
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output


@pytest.mark.anyio
async def test_an_invocation_timeout_kills_its_process_tree_and_keeps_the_session(
    tmp_path: Path,
) -> None:
    async with _session_in_this_test(tmp_path) as shell:
        grandchild_pid_file = tmp_path / "grandchild.pid"
        hung = await shell.spawn(
            (
                "bash",
                "-c",
                f"sleep 60 & echo $! > {grandchild_pid_file}; wait",
            ),
            2,
        )
        sibling = await shell.spawn(("echo", "sibling"), None)
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            await asyncio.wait_for(
                hung.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        assert getattr(raised.value, "still_running", False) is False
        grandchild_pid = await _read_pid(grandchild_pid_file)
        assert hung.running_as is None

        assert (
            await asyncio.wait_for(
                sibling.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        ).stdout == ("sibling")
        after = await asyncio.wait_for(
            shell.execute(("echo", "after"), 5), RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert after.stdout == "after"
        assert shell.failure_summary is None
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while psutil.pid_exists(grandchild_pid):
                await asyncio.sleep(0.05)
        await _nothing_runs_under(shell)


@pytest.mark.anyio
async def test_a_builtin_still_changes_the_session_it_runs_in(
    tmp_path: Path,
) -> None:
    async with _session_in_this_test(tmp_path) as shell:
        (tmp_path / "nested").mkdir()
        await asyncio.wait_for(
            shell.execute(("cd", "nested"), 5), RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        exported = await asyncio.wait_for(
            shell.execute(("export", "KEPT=value"), 5),
            RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        printed = await asyncio.wait_for(
            shell.execute(("bash", "-c", 'printf "%s %s" "$PWD" "$KEPT"'), 5),
            RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        assert exported.exit_code == 0
        assert printed.stdout == f"{(tmp_path / 'nested').resolve()} value"


@pytest.mark.anyio
async def test_closing_a_session_kills_the_invocation_it_was_running(
    tmp_path: Path,
) -> None:
    async with _session_in_this_test(tmp_path) as shell:
        pid_file = tmp_path / "running.pid"
        running = await shell.spawn(
            ("bash", "-c", f"echo $$ > {pid_file}; exec sleep 60"), None
        )
        running_pid = await _read_pid(pid_file)
        await shell.stop()

        with pytest.raises(RuntimeError):
            await running.result()
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while psutil.pid_exists(running_pid):
                await asyncio.sleep(0.05)


@pytest.mark.anyio
async def test_a_timed_out_invocation_carries_what_it_wrote(
    tmp_path: Path,
) -> None:
    async with _session_in_this_test(tmp_path) as shell:
        hung = await shell.spawn(
            ("bash", "-c", "echo out; echo err >&2; exec sleep 60"), 1
        )

        with pytest.raises(subprocess.TimeoutExpired) as raised:
            await asyncio.wait_for(
                hung.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )

        assert (raised.value.output, raised.value.stderr) == ("out", "err")
        assert hung.output().stdout == "out"
        assert hung.output().stderr == "err"


@pytest.mark.anyio
async def test_cancelling_a_running_command_kills_its_tree_and_nothing_else(
    tmp_path: Path,
) -> None:
    async with _session_in_this_test(tmp_path) as shell:
        await _run(shell, "export", "KEPT=value")
        grandchild_pid_file = tmp_path / "grandchild.pid"
        running = await shell.spawn(
            ("bash", "-c", f"sleep 60 & echo $! > {grandchild_pid_file}; wait"), None
        )
        queued = await shell.spawn(("bash", "-c", 'printf "%s" "$KEPT"'), None)
        grandchild_pid = await _read_pid(grandchild_pid_file)
        grandchild_identity = capture_process_identity(grandchild_pid)
        assert grandchild_identity is not None
        assert await _started(running) is ShellRunningAs.PROCESS_GROUP
        assert queued.running_as is ShellRunningAs.NOT_STARTED

        outcome = await shell.cancel_invocation(running.invocation_id)

        assert outcome is ShellCancelOutcome.CANCELLED
        assert running.completion.cancelled()
        # Cancellation ends the owned process; its reaping may belong to init.
        still_alive = process_identity_still_alive(grandchild_identity)
        observation = {}
        if still_alive:
            try:
                observation = {
                    **psutil.Process(grandchild_pid).as_dict(
                        attrs=("pid", "ppid", "status", "create_time")
                    ),
                    "pgid": os.getpgid(grandchild_pid),
                }
            except (psutil.NoSuchProcess, ProcessLookupError):
                observation = {"status": "gone"}
            except psutil.AccessDenied:
                observation = {"status": "unreadable"}
        assert not still_alive, (
            grandchild_identity,
            observation,
        )
        assert (
            await asyncio.wait_for(
                queued.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        ).stdout == "value"
        assert await _run(shell, "echo", "after") == "after"
        assert shell.failure_summary is None
        assert (
            await shell.cancel_invocation(running.invocation_id)
            is ShellCancelOutcome.ALREADY_ENDED
        )
        await _nothing_runs_under(shell)


@pytest.mark.anyio
async def test_cancelling_a_queued_invocation_means_it_never_runs(
    tmp_path: Path,
) -> None:
    async with (
        _release_gate(tmp_path / "head.release") as gate,
        _session_in_this_test(tmp_path) as shell,
    ):
        ran = tmp_path / "ran"
        head = await shell.spawn(("bash", "-c", gate.wait_command), None)
        skipped = await shell.spawn(("touch", str(ran)), None)
        tail = await shell.spawn(("echo", "tail"), None)

        outcome = await shell.cancel_invocation(skipped.invocation_id)

        assert outcome is ShellCancelOutcome.CANCELLED
        assert skipped.completion.cancelled()
        gate.release()
        assert (
            await asyncio.wait_for(
                head.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        ).exit_code == 0
        assert (
            await asyncio.wait_for(
                tail.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        ).stdout == "tail"
        assert not ran.exists()


@pytest.mark.anyio
async def test_a_builtin_timeout_settles_the_handle_and_keeps_its_session(
    tmp_path: Path,
) -> None:
    async with (
        _release_gate(tmp_path / "builtin.release") as gate,
        _session_in_this_test(tmp_path) as shell,
    ):
        (tmp_path / "slow.sh").write_text(
            f"echo early\n{gate.wait_command}\necho late\nexport FROM_SCRIPT=kept\n"
        )
        builtin = await shell.spawn(("source", "slow.sh"), 1)
        behind = await shell.spawn(("bash", "-c", 'printf "%s" "$FROM_SCRIPT"'), None)
        assert await _started(builtin) is ShellRunningAs.SESSION_SHELL

        outcome = await shell.cancel_invocation(builtin.invocation_id)

        assert outcome is ShellCancelOutcome.RUNS_IN_SESSION_SHELL
        assert not builtin.completion.done()
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            await asyncio.wait_for(
                builtin.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        assert getattr(raised.value, "still_running", False) is True
        stdout = _expired_stdout(raised.value)
        assert "early" in stdout
        assert behind.running_as is ShellRunningAs.NOT_STARTED
        assert builtin.running_as is ShellRunningAs.SESSION_SHELL
        assert (
            await shell.cancel_invocation(builtin.invocation_id)
            is ShellCancelOutcome.RUNS_IN_SESSION_SHELL
        )
        gate.release()
        assert (
            await asyncio.wait_for(
                behind.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        ).stdout == "kept"
        assert shell.failure_summary is None
        assert builtin.running_as is None


@pytest.mark.anyio
async def test_a_builtin_with_no_deadline_runs_until_it_returns(
    tmp_path: Path,
) -> None:
    async with (
        _release_gate(tmp_path / "builtin.release") as gate,
        _session_in_this_test(tmp_path) as shell,
    ):
        (tmp_path / "slow.sh").write_text(
            f"{gate.wait_command}\nexport FROM_SCRIPT=kept\n"
        )
        builtin = await shell.spawn(("source", "slow.sh"), None)
        behind = await shell.spawn(("bash", "-c", 'printf "%s" "$FROM_SCRIPT"'), None)
        assert await _started(builtin) is ShellRunningAs.SESSION_SHELL
        assert not builtin.completion.done()
        assert behind.running_as is ShellRunningAs.NOT_STARTED
        gate.release()
        assert (
            await asyncio.wait_for(
                builtin.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        ).exit_code == 0
        assert (
            await asyncio.wait_for(
                behind.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        ).stdout == "kept"
        assert shell.failure_summary is None


@pytest.mark.anyio
async def test_a_cancel_that_races_the_end_never_reaches_the_next_command(
    tmp_path: Path,
) -> None:
    async with _session_in_this_test(tmp_path) as shell:
        for attempt in range(25):
            finishing = await shell.spawn(("true",), None)
            following = await shell.spawn(("echo", f"n{attempt}"), 30)
            await shell.cancel_invocation(finishing.invocation_id)
            result = await asyncio.wait_for(
                following.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert (result.stdout, result.exit_code) == (f"n{attempt}", 0)
        await _nothing_runs_under(shell)


@pytest.mark.anyio
async def test_both_streams_are_read_while_the_command_runs_and_in_arrival_order(
    tmp_path: Path,
) -> None:
    async with (
        _release_gate(tmp_path / "streams.release") as gate,
        _session_in_this_test(tmp_path) as shell,
    ):
        running = await shell.spawn(
            (
                "bash",
                "-c",
                f"echo o1; {gate.wait_command}; echo e1 >&2; {gate.wait_command}; "
                f"echo o2; {gate.wait_command}; echo e2 >&2; {gate.wait_command}; "
                f"echo >&2; {gate.wait_command}; printf open; {gate.wait_command}",
            ),
            None,
        )
        for stdout, stderr in (
            ("o1", ""),
            ("o1", "e1"),
            ("o1\no2", "e1"),
            ("o1\no2", "e1\ne2"),
            ("o1\no2", "e1\ne2\n"),
        ):
            async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while (running.output().stdout, running.output().stderr) != (
                    stdout,
                    stderr,
                ):
                    await asyncio.sleep(0.01)
            gate.release()
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while (running.output().stdout, running.output().stderr) != (
                "o1\no2\nopen",
                "e1\ne2\n",
            ):
                await asyncio.sleep(0.01)
        live = running.output()

        assert not running.completion.done()
        assert live.stderr == "e1\ne2\n"
        assert [(run.stream, run.lines) for run in live.order] == [
            (ShellStream.STDOUT, 1),
            (ShellStream.STDERR, 1),
            (ShellStream.STDOUT, 1),
            # Each entry is what one read brought, so two writes are two.
            (ShellStream.STDERR, 1),
            (ShellStream.STDERR, 1),
        ]
        gate.release()
        result = await asyncio.wait_for(
            running.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert (result.stdout, result.stderr) == ("o1\no2\nopen", "e1\ne2")
        assert [(run.stream, run.lines) for run in result.order] == [
            (ShellStream.STDOUT, 1),
            (ShellStream.STDERR, 1),
            (ShellStream.STDOUT, 1),
            (ShellStream.STDERR, 1),
            (ShellStream.STDOUT, 1),
        ]
        times = [run.at for run in result.order]
        assert times == sorted(times)
        assert running.output() == result.output


@pytest.mark.anyio
async def test_a_script_that_redirects_the_session_does_not_stall_it(
    tmp_path: Path,
) -> None:
    async with _session_in_this_test(tmp_path) as shell:
        (tmp_path / "quiet.sh").write_text("exec >/dev/null 2>&1\n")

        sourced = await asyncio.wait_for(
            shell.execute(("source", "quiet.sh"), None),
            RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        after = await asyncio.wait_for(
            shell.execute(("true",), None), RUNTIME_OBSERVATION_BUDGET_SECONDS
        )

        assert (sourced.exit_code, after.exit_code) == (0, 0)
        assert shell.failure_summary is None


@pytest.mark.anyio
async def test_what_the_session_shell_writes_while_it_runs_a_command_is_not_its_stderr(
    tmp_path: Path,
) -> None:
    """Only the command's own process group writes the command's stderr.

    The session's bash forks the command and speaks for itself while it does:
    a forked child whose `setpgid` loses a race with its parent's says so on
    the descriptor 2 it inherited, before any redirection of the command
    applies. A DEBUG trap makes the session's bash write on its own descriptor
    2 before every command it runs for the invocation, which covers each
    point where that descriptor is inherited.
    """

    (tmp_path / "speaks.sh").write_text("trap 'echo session-shell >&2' DEBUG\n")
    async with _session_in_this_test(tmp_path) as shell:
        await asyncio.wait_for(
            shell.execute(("source", "speaks.sh"), None),
            RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )

        result = await asyncio.wait_for(
            shell.execute(("bash", "-c", "echo out; echo err >&2; exit 3"), None),
            RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        cancelled = await shell.spawn(("sleep", "60"), None)
        await _started(cancelled)
        outcome = await shell.cancel_invocation(cancelled.invocation_id)
        timed_out = await shell.spawn(("bash", "-c", "echo late >&2; sleep 60"), 1)
        with pytest.raises(subprocess.TimeoutExpired) as expired:
            await asyncio.wait_for(
                timed_out.result(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        failure = shell.failure_summary

    assert (result.stdout, result.stderr, result.exit_code) == ("out", "err", 3)
    assert outcome is ShellCancelOutcome.CANCELLED
    assert expired.value.stderr == "late"
    assert failure is None


@pytest.mark.anyio
async def test_a_script_the_session_runs_starts_its_commands_in_the_sessions_group(
    tmp_path: Path,
) -> None:
    """Job control is for the one command the session ends alone.

    A script the session's own bash runs forks its commands the way any
    script does, in the group of the bash that runs it, so none of them is a
    job of its own whose `setpgid` can race.
    """

    (tmp_path / "groups.sh").write_text(
        "ps -o pgid= -p $$\nbash -c 'ps -o pgid= -p $$'\n"
    )
    async with _session_in_this_test(tmp_path) as shell:
        sourced = await asyncio.wait_for(
            shell.execute(("source", "groups.sh"), None),
            RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        alone = await _run(shell, "bash", "-c", "ps -o pid=,pgid= -p $$")

    session_group, child_group = (int(line) for line in sourced.stdout.split())
    own_pid, own_group = (int(field) for field in alone.split())
    assert child_group == session_group
    assert own_group == own_pid
    assert own_group != session_group


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS setpgid and exec race")
async def test_a_command_starts_only_after_the_session_has_finished_forking_it(
    tmp_path: Path,
) -> None:
    """A command that outruns its own fork can miss its process group.

    Bash sets a job's group in the parent and in the child. macOS can lose both
    calls when the child replaces itself while the parent's is under way, so the
    command waits for the session. This holds the session right after the fork,
    for as long as a command that does not wait would need to run.
    """

    (tmp_path / "hold.sh").write_text(
        "hold() {\n"
        '    [ "$!" = "$last_job" ] && return\n'
        "    last_job=$!\n"
        '    [ -n "$held" ] && return\n'
        "    held=1\n"
        "    for _ in {1..100}; do\n"
        "        [ -s order ] && break\n"
        "        command sleep 0.02\n"
        "    done\n"
        "    echo session >> order\n"
        "}\n"
        "last_job=$!\n"
        "trap hold DEBUG\n"
    )
    async with _session_in_this_test(tmp_path) as shell:
        await _run(shell, "source", "hold.sh")
        await _run(shell, "bash", "-c", "echo command >> order")

    assert (tmp_path / "order").read_text().split() == ["session", "command"]


@pytest.mark.anyio
async def test_a_command_gets_its_streams_and_none_of_the_sessions_own_descriptors(
    tmp_path: Path,
) -> None:
    """What the session uses to start and end a command stays with the session."""

    (tmp_path / "unmarked").write_text('echo "unmarked $1"\n')
    (tmp_path / "unmarked").chmod(0o755)
    async with _session_in_this_test(tmp_path) as shell:
        arguments = await _run(shell, "eval", 'echo "count=$#"')
        descriptors = await _run(shell, "bash", "-c", "echo /dev/fd/*")
        unmarked = await _run(shell, "./unmarked", "a b")
        fed = await shell.spawn_with_env(
            ("bash", "-c", "cat; echo /dev/fd/*"), None, stdin_text="fed"
        )
        fed_output = (
            await asyncio.wait_for(fed.result(), RUNTIME_OBSERVATION_BUDGET_SECONDS)
        ).stdout

    # The glob holds the directory itself open while it reads it.
    assert arguments == "count=0"
    assert len(descriptors.split()) <= 4, descriptors
    assert fed_output.splitlines()[0] == "fed"
    assert len(fed_output.splitlines()[1].split()) <= 4, fed_output
    assert unmarked == "unmarked a b"


@pytest.mark.anyio
@pytest.mark.parametrize("stop", ["cancel", "close"])
async def test_stopping_a_script_leaves_no_process_it_started(
    tmp_path: Path, stop: str
) -> None:
    """A process whose own parent has exited still belongs to its script."""

    (tmp_path / "script.sh").write_text(
        "(sleep 600 & echo $! > orphan.pid)\n"
        "sleep 600 & echo $! > child.pid\n"
        "echo $$ > script.pid\n"
        "wait\n"
    )
    async with _session_in_this_test(tmp_path) as shell:
        running = await shell.spawn(("bash", "script.sh"), None)
        owned = []
        for name in ("orphan.pid", "child.pid", "script.pid"):
            identity = capture_process_identity(await _read_pid(tmp_path / name))
            assert identity is not None
            owned.append(identity)

        if stop == "cancel":
            outcome = await shell.cancel_invocation(running.invocation_id)
            assert outcome is ShellCancelOutcome.CANCELLED
        else:
            await shell.stop()

        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while any(process_identity_still_alive(identity) for identity in owned):
                await asyncio.sleep(0.05)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "options", [("-e",), ("-u",), ("-o", "pipefail"), ("-eu", "-o", "pipefail")]
)
async def test_a_session_with_strict_options_runs_on(
    tmp_path: Path, options: tuple[str, ...]
) -> None:
    """A command that fails is reported by its exit code, whatever ran it."""

    async def ran(*command: str) -> tuple[str, int | None]:
        result = await asyncio.wait_for(
            shell.execute(command, None), RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        return result.stdout, result.exit_code

    async with _session_in_this_test(tmp_path) as shell:
        before = await ran("set", "+o")
        assert await ran("set", *options) == ("", 0)
        strict = await ran("set", "+o")
        assert strict != before

        assert await ran("bash", "-c", "echo external") == ("external", 0)
        assert await ran("bash", "-c", "echo said; exit 7") == ("said", 7)
        assert (await ran("cd", "missing"))[1] == 1
        assert (await ran("no-such-command"))[1] == 127
        hung = await shell.spawn(("sleep", "600"), None)
        await _started(hung)
        assert (
            await shell.cancel_invocation(hung.invocation_id)
            is ShellCancelOutcome.CANCELLED
        )
        # The command leaves unread more than a pipe holds.
        fed = await shell.spawn_with_env(
            ("bash", "-c", "exec <&-; echo unread"), None, stdin_text="x" * 200_000
        )
        unread = await asyncio.wait_for(
            fed.result(), RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert (unread.stdout, unread.exit_code) == ("unread", 0)

        assert await ran("set", "+o") == strict
        assert shell.failure_summary is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "script",
    [
        "set -e\necho begun >> steps\nfalse\necho after >> steps\n",
        "set -u\necho begun >> steps\necho $missing\necho after >> steps\n",
    ],
)
async def test_a_strict_script_the_session_runs_itself_ends_where_it_fails(
    tmp_path: Path, script: str
) -> None:
    """The options keep their meaning: the bash that ran the script exits."""

    (tmp_path / "strict.sh").write_text(script)
    async with _session_in_this_test(tmp_path) as shell:
        separate = await asyncio.wait_for(
            shell.execute(("bash", "strict.sh"), None),
            RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        sourced = await shell.spawn(("source", "strict.sh"), None)
        with pytest.raises(ShellSessionEndedItself) as raised:
            await asyncio.wait_for(sourced.result(), RUNTIME_OBSERVATION_BUDGET_SECONDS)

        assert separate.exit_code
        assert raised.value.exit_status == separate.exit_code
        assert shell.failure_summary is not None
        assert (tmp_path / "steps").read_text().split() == ["begun", "begun"]


@pytest.mark.anyio
async def test_closing_a_session_fails_what_it_ran_and_what_it_queued(
    tmp_path: Path,
) -> None:
    async with _session_in_this_test(tmp_path) as shell:
        ran = tmp_path / "ran"
        running = await shell.spawn(("sleep", "60"), 30)
        queued = await shell.spawn(("touch", str(ran)), None)
        await _started(running)

        await shell.stop()

        for invocation in (running, queued):
            with pytest.raises(RuntimeError):
                await invocation.result()
            assert invocation.running_as is None
        assert not ran.exists()


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS shell process ownership")
@pytest.mark.parametrize("stop", ["cancel", "close"])
async def test_shell_stop_releases_a_listener_in_a_new_session(
    tmp_path: Path, stop: str
) -> None:
    ready = tmp_path / "listener-port"
    listener = (
        "import os, signal, socket, sys\n"
        "os.setsid()\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "with socket.socket() as sock:\n"
        "    sock.bind(('127.0.0.1', 0))\n"
        "    sock.listen()\n"
        "    with open(sys.argv[1], 'w') as report:\n"
        "        print(sock.getsockname()[1], file=report)\n"
        "    signal.pause()\n"
    )
    async with _session_in_this_test(tmp_path) as shell:
        invocation = await shell.spawn(
            (
                "bash",
                "-c",
                '"$1" -c "$2" "$3" & echo $! > listener.pid; wait',
                "listener",
                sys.executable,
                listener,
                str(ready),
            ),
            None,
        )
        pid = await _read_pid(tmp_path / "listener.pid")
        process = psutil.Process(pid)
        try:
            port = await _read_pid(ready)
            if stop == "cancel":
                outcome = await shell.cancel_invocation(invocation.invocation_id)
                assert outcome is ShellCancelOutcome.CANCELLED
                with pytest.raises(asyncio.CancelledError):
                    await invocation.result()
            else:
                await shell.stop()
            with (
                pytest.raises(ConnectionRefusedError),
                socket.create_connection(
                    ("127.0.0.1", port), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                ),
            ):
                pass
        finally:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
