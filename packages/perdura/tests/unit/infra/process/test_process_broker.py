from __future__ import annotations

import array
import asyncio
import os
import signal
import socket
import sys
from unittest.mock import Mock

import anyio
import psutil
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.process.descriptor_tokens import descriptor_token
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.process.process_broker import (
    ExitOutcome,
    ProcessBroker,
    ProcessBrokerLost,
)
from perdura.infra.process.process_liveness import (
    capture_process_identity,
    kill_process_identity,
    process_identity_still_alive,
)
from perdura.infra.process.protocol import ProcessStreamMode, ReapSource
from perdura.infra.runtime.sandbox import isolated_bootstrap
from perdura.infra.runtime.sandbox.bootstrap_view import (
    acknowledge_bootstrap_view,
    bootstrap_view_channel,
    receive_bootstrap_view,
)


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="native view export"
)
def test_bootstrap_view_reports_eof_even_when_spawn_identity_was_not_captured() -> None:
    process = Mock(spec=ManagedProcess)
    process.kind = ManagedProcessKind.AGENT_BOOTSTRAP
    process.identity = None
    # Exercise the decoder's empty-read path; production also watches the
    # bootstrap process.
    receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with receiver:
        sender.close()
        receiver.setblocking(False)
        with pytest.raises(ConnectionResetError):
            receive_bootstrap_view(receiver, process=process)


# Survives SIGTERM, so the only way a caller releases it is the escalation to
# SIGKILL that `ManagedProcess.terminate` performs after its grace expires.
_SIGTERM_IGNORING_CHILD = """
import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(30)
"""

# Reports the descriptor it was told to use and every descriptor it can see, so
# one child answers both "did the right one arrive" and "did anything else".
_DESCRIPTOR_CHILD = """
import os, sys
target = int(sys.argv[1])
visible = []
for candidate in range(64):
    try:
        os.fstat(candidate)
    except OSError:
        continue
    visible.append(candidate)
os.lseek(target, 0, os.SEEK_SET)
payload = os.read(target, 64).decode("ascii")
print(f"{payload}|{target}|{','.join(str(fd) for fd in visible)}")
"""


@pytest.mark.anyio
async def test_process_broker_launches_without_blocking_the_host_loop() -> None:
    heartbeat_count = 0
    heartbeat_stop = asyncio.Event()

    async def heartbeat() -> None:
        nonlocal heartbeat_count
        while not heartbeat_stop.is_set():
            heartbeat_count += 1
            await asyncio.sleep(0)

    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        heartbeat_task = asyncio.create_task(heartbeat())
        try:
            process = await registry.spawn(
                (sys.executable, "-c", "print('broker-ready')"),
                kind=ManagedProcessKind.PROBE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            output = await process.communicate(
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        finally:
            heartbeat_stop.set()
            await heartbeat_task

    assert output.returncode == 0
    assert output.stdout == b"broker-ready\n"
    assert output.stderr == b""
    assert heartbeat_count > 1
    assert registry.live_count == 0


@pytest.mark.anyio
async def test_process_broker_loss_terminally_fails_a_live_process() -> None:
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        process = await registry.spawn(
            (sys.executable, "-c", "import time; time.sleep(60)"),
            kind=ManagedProcessKind.PROBE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await broker.kill_for_test()
        with pytest.raises(ProcessBrokerLost, match="process broker exited"):
            await process.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert registry.live_count == 0


@pytest.mark.anyio
async def test_every_concurrent_child_reaches_exec_while_siblings_stay_alive() -> None:
    """No launch may depend on work running between fork and exec.

    Each live child leaves a waitpid thread behind, so keeping the first batch
    running is what makes every later fork happen in a multi-threaded process.
    A child that never reaches exec produces no output and no return code, which
    is the failure this contract exists to catch -- on any platform, not only
    under emulation.
    """

    resident_count = 6
    probe_count = 12

    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        residents = [
            await registry.spawn(
                (sys.executable, "-c", "import time; time.sleep(120)"),
                kind=ManagedProcessKind.COMPUTE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            for _ in range(resident_count)
        ]
        try:

            async def _probe(index: int) -> tuple[int, bytes]:
                process = await registry.spawn(
                    (sys.executable, "-c", f"print('exec-reached-{index}')"),
                    kind=ManagedProcessKind.PROBE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                output = await process.communicate(
                    timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                return index, output.stdout

            results = await asyncio.gather(
                *(_probe(index) for index in range(probe_count))
            )
        finally:
            for resident in residents:
                await resident.terminate(grace_s=2.0)

    for index, stdout in results:
        assert stdout == f"exec-reached-{index}\n".encode()
    assert registry.live_count == 0


@pytest.mark.anyio
async def test_only_declared_descriptors_reach_the_child(tmp_path) -> None:
    """A declared descriptor arrives under the child's own numbering; nothing else does."""

    declared = tmp_path / "declared.txt"
    declared.write_text("declared-payload", encoding="ascii")
    undeclared = tmp_path / "undeclared.txt"
    undeclared.write_text("undeclared-payload", encoding="ascii")

    declared_fd = os.open(declared, os.O_RDONLY)
    undeclared_fd = os.open(undeclared, os.O_RDONLY)
    os.set_inheritable(declared_fd, True)
    os.set_inheritable(undeclared_fd, True)
    try:
        async with ProcessBroker.running() as broker:
            registry = ProcessRegistry(broker)
            process = await registry.spawn(
                (
                    sys.executable,
                    "-c",
                    _DESCRIPTOR_CHILD,
                    descriptor_token(declared_fd),
                ),
                kind=ManagedProcessKind.PROBE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=(declared_fd,),
            )
            output = await process.communicate(
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
    finally:
        os.close(declared_fd)
        os.close(undeclared_fd)

    assert output.returncode == 0, output.stderr
    payload, target, visible = output.stdout.decode("ascii").strip().split("|")
    assert payload == "declared-payload"
    visible_descriptors = {int(item) for item in visible.split(",") if item}
    assert int(target) in visible_descriptors
    # Standard streams plus the one declared descriptor, and nothing besides.
    assert visible_descriptors - {0, 1, 2} == {int(target)}


@pytest.mark.anyio
async def test_broker_close_confirms_an_owned_child_that_exits_on_sigterm(
    tmp_path,
) -> None:
    """The broker asks an owned child to exit and confirms that exit."""

    marker = tmp_path / "term"
    child = (
        "import pathlib, signal, sys, time\n"
        f"marker = pathlib.Path({str(marker)!r})\n"
        "def stop(*_args):\n"
        "    marker.write_text('term', encoding='utf-8')\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        process = await registry.spawn(
            (sys.executable, "-c", child),
            kind=ManagedProcessKind.SHELL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            new_session=True,
        )
        assert process.stdout is not None
        announced = await process.stdout.readline()
        assert announced.strip() == b"ready"
        identity = capture_process_identity(process.pid)
        await broker.aclose(timeout=2.0)

    assert marker.read_text(encoding="utf-8") == "term"
    assert identity is not None
    assert not process_identity_still_alive(identity)
    assert registry.live_identities() == ()


@pytest.mark.anyio
async def test_broker_close_confirms_or_retains_a_term_resistant_child() -> None:
    """A child that ignores SIGTERM is reaped, or its identity stays owed.

    Close has one escalation interval. Spending that interval on the ignored
    SIGTERM and then dropping the child from the owned maps is neither a
    confirmed exit nor retained debt.
    """

    child = (
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    identity = None
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        process = await registry.spawn(
            (sys.executable, "-c", child),
            kind=ManagedProcessKind.SHELL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=subprocess_environment(),
            new_session=True,
        )
        assert process.stdout is not None
        announced = await process.stdout.readline()
        assert announced.strip() == b"ready"
        identity = capture_process_identity(process.pid)
        assert identity is not None
        assert process_identity_still_alive(identity)
        await broker.aclose(timeout=10.0)

        confirmed = (
            process.returncode is not None
            and process.reap_source is ReapSource.OS_WAIT
            and not process_identity_still_alive(identity)
            and registry.live_identities() == ()
        )
        retained = process.pid in registry.live_identities() or any(
            owed == identity for owed in broker.unreleased_identities()
        )
        assert confirmed or retained
    if identity is not None and process_identity_still_alive(identity):
        os.kill(identity.pid, signal.SIGKILL)


@pytest.mark.anyio
async def test_a_new_session_child_is_terminated_through_its_process_group() -> None:
    """New-session ownership stays signalable after the launch callback is gone."""

    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        process = await registry.spawn(
            (sys.executable, "-c", "import time; time.sleep(120)"),
            kind=ManagedProcessKind.SHELL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            new_session=True,
        )
        assert process.is_alive
        returncode = await process.terminate(grace_s=5.0)

    assert returncode is not None
    assert registry.live_count == 0


@pytest.mark.anyio
async def test_a_cancelled_run_escalates_to_sigkill_and_unregisters_its_child() -> None:
    """Cancelling a `run` still releases the child it started.

    The child ignores SIGTERM, so only the escalation to SIGKILL ends it.
    Cancellation is delivered the way a syscall guard, a Step kill or a Job
    stop delivers it -- an enclosing cancel scope -- which re-delivers until
    the scope exits, so an unshielded `finally` never reaches SIGKILL.
    """

    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)

        async def run_the_child() -> None:
            await registry.run(
                (sys.executable, "-c", _SIGTERM_IGNORING_CHILD),
                env=subprocess_environment(),
                timeout=30.0,
            )

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(run_the_child)
            while not registry.live_identities():
                await anyio.sleep(0.01)
            (pid,) = registry.live_identities()
            identity = capture_process_identity(pid)
            task_group.cancel_scope.cancel()

    assert identity is not None
    assert registry.live_identities() == ()
    assert not process_identity_still_alive(identity)


@pytest.mark.anyio
async def test_dispatch_carries_a_liveness_fallback_exit_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    program = """
import json, os, sys
print(json.dumps({"kind": "ready"}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if request["kind"] == "spawn":
        process_id = request["process_id"]
        print(json.dumps({"kind": "acquired", "process_id": process_id, "pid": os.getpid()}), flush=True)
        print(json.dumps({"kind": "spawned", "request_id": request["request_id"], "process_id": process_id, "pid": os.getpid()}), flush=True)
    elif request["kind"] == "confirm":
        print(json.dumps({"kind": "exited", "process_id": request["process_id"], "returncode": None, "reap_source": "liveness_fallback"}), flush=True)
        print(json.dumps({"kind": "exited", "process_id": request["process_id"], "returncode": 0, "reap_source": "os_wait"}), flush=True)
    elif request["kind"] == "shutdown":
        break
"""
    create = asyncio.create_subprocess_exec

    async def launch(*args, **kwargs):
        return await create(sys.executable, "-c", program, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    async with ProcessBroker.running() as broker:
        child = await broker.spawn(
            ("fixture",),
            process_kind=ManagedProcessKind.PROBE,
            cwd=None,
            env={},
            stdin=ProcessStreamMode.DEVNULL,
            stdout=ProcessStreamMode.DEVNULL,
            stderr=ProcessStreamMode.DEVNULL,
            new_session=False,
            inherited_descriptors=(),
        )
        assert await child.exited == ExitOutcome(
            returncode=None, reap_source=ReapSource.LIVENESS_FALLBACK
        )

        next_child = await broker.spawn(
            ("fixture",),
            process_kind=ManagedProcessKind.PROBE,
            cwd=None,
            env={},
            stdin=ProcessStreamMode.DEVNULL,
            stdout=ProcessStreamMode.DEVNULL,
            stderr=ProcessStreamMode.DEVNULL,
            new_session=False,
            inherited_descriptors=(),
        )
        assert await next_child.exited == await child.exited


@pytest.mark.anyio
async def test_bootstrap_private_export_transfers_a_descriptor_without_inheriting_an_alias(
    tmp_path,
) -> None:
    source = tmp_path / "held-source"
    source.write_bytes(b"held-source-bytes")
    program = """
import array, os, socket, stat, sys
endpoint = int(sys.argv.pop())
channel = socket.socket(fileno=endpoint)
open_sockets = [fd for fd in range(64)
                if os.path.exists(f'/dev/fd/{fd}')
                and stat.S_ISSOCK(os.fstat(fd).st_mode)]
source = os.open(sys.argv[1], os.O_RDONLY | os.O_CLOEXEC)
channel.sendmsg([b'held-view'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [source]))])
os.close(source)
if channel.recv(1) != b'x':
    raise RuntimeError('export was not acknowledged')
channel.close()
remaining_sockets = [fd for fd in range(64)
                     if os.path.exists(f'/dev/fd/{fd}')
                     and stat.S_ISSOCK(os.fstat(fd).st_mode)]
print(repr((open_sockets == [endpoint], endpoint > 2, remaining_sockets)), file=sys.stderr)
"""
    receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    receiver.settimeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
    received: list[int] = []
    try:
        async with ProcessBroker.running() as broker:
            registry = ProcessRegistry(broker)
            process = await ManagedProcess.spawn_bootstrap(
                (sys.executable, "-I", "-S", "-c", program, str(source)),
                view_export=sender,
                registry=registry,
            )
            sender.close()
            payload, ancillary, flags, _address = await asyncio.to_thread(
                receiver.recvmsg, 64, socket.CMSG_SPACE(array.array("i").itemsize)
            )
            for level, kind, data in ancillary:
                if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                    descriptors = array.array("i")
                    descriptors.frombytes(data)
                    received.extend(descriptors)
            assert payload == b"held-view"
            assert not flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC)
            assert len(received) == 1
            assert os.read(received[0], 64) == b"held-source-bytes"
            receiver.send(b"x")
            output = await process.communicate(
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert output.returncode == 0
            assert output.stdout == b""
            assert output.stderr == b"(True, True, [])\n"
            assert registry.live_count == 0
    finally:
        for descriptor in received:
            os.close(descriptor)
        receiver.close()
        sender.close()


# bubblewrap's monitor and its pid 1 close every descriptor but the standard
# streams and then wait for the program (close_extra_fds, bubblewrap 0.6 to 0.11).
_LAUNCHER_THAT_WAITS = """
import os, sys
program = os.fork()
if program:
    os.closerange(3, 1024)
    _, status = os.waitpid(program, 0)
    raise SystemExit(os.waitstatus_to_exitcode(status))
os.execv(sys.argv[1], sys.argv[1:])
"""

_SANDBOX_THAT_CLOSES_ITS_CHANNEL = """
import os, runpy, sys, threading
endpoint = int(sys.argv.pop())
runpy.run_path(sys.argv[1])['export_initial_view'](endpoint)
os.close(endpoint)
threading.Event().wait()
"""


@pytest.mark.anyio
async def test_only_the_sandbox_process_holds_its_channel_open() -> None:
    """The Host sees a channel the sandbox closed, whatever its launcher keeps."""

    receiver, sender = bootstrap_view_channel()
    receiver.settimeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
    try:
        async with ProcessBroker.running() as broker:
            process = await ManagedProcess.spawn_bootstrap(
                (
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    _LAUNCHER_THAT_WAITS,
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    _SANDBOX_THAT_CLOSES_ITS_CHANNEL,
                    isolated_bootstrap.__file__,
                ),
                view_export=sender,
                registry=ProcessRegistry(broker),
            )
            sender.close()
            try:
                view = await asyncio.to_thread(receiver.recv, 128)
                assert view
                receiver.send(isolated_bootstrap.VIEW_EXPORT_ACK)
                assert await asyncio.to_thread(receiver.recv, 1) == b""
                assert process.is_alive
            finally:
                await process.hard_kill(wait_timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        receiver.close()
        sender.close()


_SANDBOX_THAT_EXITS = """
import runpy, sys
runpy.run_path(sys.argv[1])['export_initial_view'](int(sys.argv.pop()))
raise SystemExit(17)
"""


@pytest.mark.anyio
async def test_ending_a_dying_sandbox_keeps_the_status_its_launcher_reports() -> None:
    """The channel ends before a launcher has reported the sandbox's own exit."""

    receiver, sender = bootstrap_view_channel()
    receiver.settimeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
    try:
        async with ProcessBroker.running() as broker:
            process = await ManagedProcess.spawn_bootstrap(
                (
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    _LAUNCHER_THAT_WAITS,
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    _SANDBOX_THAT_EXITS,
                    isolated_bootstrap.__file__,
                ),
                view_export=sender,
                registry=ProcessRegistry(broker),
            )
            sender.close()
            try:
                assert await asyncio.to_thread(receiver.recv, 128)
                (sandbox,) = psutil.Process(process.pid).children()
                identity = capture_process_identity(sandbox.pid)
                assert identity is not None
                receiver.send(isolated_bootstrap.VIEW_EXPORT_ACK)
                assert await asyncio.to_thread(receiver.recv, 1) == b""
                kill_process_identity(identity)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    assert await process.wait() == 17
            finally:
                await process.hard_kill(wait_timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        receiver.close()
        sender.close()


@pytest.mark.anyio
async def test_private_bootstrap_export_does_not_enable_arbitrary_stdout_descriptors() -> (
    None
):
    receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        async with ProcessBroker.running() as broker:
            registry = ProcessRegistry(broker)
            with pytest.raises(ValueError):
                await registry.spawn(
                    (sys.executable, "-I", "-S", "-c", "pass"),
                    kind=ManagedProcessKind.SHELL,
                    stdout=sender.fileno(),
                )
            assert registry.live_count == 0
    finally:
        receiver.close()
        sender.close()


@pytest.mark.skipif(
    sys.platform != "linux", reason="Linux kernel namespace observation"
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    "new_session,wrong_spawn", [(False, False), (True, False), (False, True)]
)
async def test_bootstrap_observation_uses_kernel_sender_and_waits_for_owner_ack(
    new_session: bool,
    wrong_spawn: bool,
) -> None:
    receiver, sender = bootstrap_view_channel()
    receiver.settimeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
    program = """
import os, runpy, signal, sys
if sys.argv[2] == 'new-session':
    child = os.fork()
    if child:
        def stop_child(number, frame):
            os.kill(child, signal.SIGTERM)
        signal.signal(signal.SIGTERM, stop_child)
        _, status = os.waitpid(child, 0)
        raise SystemExit(os.waitstatus_to_exitcode(status))
    os.setsid()
entry = runpy.run_path(sys.argv[1])
entry['export_initial_view'](int(sys.argv.pop()))
print('startup released', file=sys.stderr)
"""
    try:
        async with ProcessBroker.running() as broker:
            registry = ProcessRegistry(broker)
            process = await ManagedProcess.spawn_bootstrap(
                (
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    program,
                    isolated_bootstrap.__file__,
                    "new-session" if new_session else "direct",
                ),
                view_export=sender,
                registry=registry,
            )
            sender.close()
            spawn_identity = process.identity
            assert spawn_identity is not None
            other: ManagedProcess | None = None
            try:
                if wrong_spawn:
                    other = await ManagedProcess.spawn(
                        (
                            sys.executable,
                            "-I",
                            "-S",
                            "-c",
                            "import time; time.sleep(30)",
                        ),
                        kind=ManagedProcessKind.AGENT_BOOTSTRAP,
                        registry=registry,
                        new_session=True,
                    )
                    with pytest.raises(PermissionError):
                        await asyncio.to_thread(
                            receive_bootstrap_view,
                            receiver,
                            process=other,
                        )
                else:
                    observation = await asyncio.to_thread(
                        receive_bootstrap_view, receiver, process=process
                    )
                    try:
                        assert (observation.sender.pid != process.pid) is new_session
                        assert observation.spawn == spawn_identity
                        assert observation.spawn_id == process.process_id
                        assert os.get_inheritable(observation.root) is False
                        assert os.fstat(observation.root).st_ino == os.stat("/").st_ino
                        acknowledge_bootstrap_view(receiver, observation)
                        output = await process.communicate(
                            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                        )
                        assert output.returncode == 0
                        assert output.stdout == b""
                        assert output.stderr == b"startup released\n"
                    finally:
                        observation.close()
            finally:
                await process.terminate(grace_s=0.1)
                if other is not None:
                    await other.terminate(grace_s=0.1)
            assert registry.live_count == 0
    finally:
        receiver.close()
        sender.close()
