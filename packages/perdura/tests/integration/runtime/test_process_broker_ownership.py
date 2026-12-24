"""Managed workloads keep bounded streams and one confirmed lifetime owner."""

from __future__ import annotations

import asyncio
import base64
import gc
import os
import signal
import sys
from collections.abc import Awaitable
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from helpers.held_loop_clock import held_loop_clock
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from loguru import logger
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import (
    BrokerSpawnedProcess,
    BrokerStartFailure,
    ProcessBroker,
    ProcessBrokerLost,
    ProcessBrokerStartFailed,
    ProcessStartUnanswered,
)
from perdura.infra.process.process_liveness import (
    capture_process_identity,
    process_identity_still_alive,
    wait_for_process_identity_exit,
)
from perdura.infra.process.protocol import (
    BROKER_REQUEST_ADAPTER,
    BROKER_RESPONSE_ADAPTER,
    PROCESS_OUTPUT_WINDOW_BYTES,
    BrokerReady,
    BrokerRequest,
    BrokerResponse,
    BrokerShutdown,
    ManagedProcessKind,
    ProcessAcquired,
    ProcessOutput,
    ProcessOutputChannel,
    ProcessOutputCredit,
    ProcessSpawned,
    ProcessStdinDrained,
    ProcessStreamMode,
)
from perdura.infra.runtime.host_restart import HostRestartReason


async def _spawn(broker: ProcessBroker, code: str) -> BrokerSpawnedProcess:
    return await broker.spawn(
        (sys.executable, "-c", code),
        process_kind=ManagedProcessKind.PROBE,
        cwd=None,
        env=subprocess_environment(),
        stdin=ProcessStreamMode.PIPE,
        stdout=ProcessStreamMode.PIPE,
        stderr=ProcessStreamMode.PIPE,
        new_session=True,
        inherited_descriptors=(),
    )


async def _bounded[T](awaitable: Awaitable[T]) -> T:
    return await asyncio.wait_for(awaitable, RUNTIME_OBSERVATION_BUDGET_SECONDS)


async def test_a_blocked_stdin_preserves_other_workload_control(
    broker_wires,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with ProcessBroker.running() as broker:
        blocked = await _spawn(
            broker, "import signal; print('ready', flush=True); signal.pause()"
        )
        assert blocked.stdout is not None
        assert await _bounded(blocked.stdout.readline()) == b"ready\n"
        writing = asyncio.create_task(
            broker.write_stdin(blocked.process_id, b"x" * (1024 * 1024), eof=False)
        )
        accepted = asyncio.Event()
        dispatch = broker_wires[broker].forward_response

        def observe_delivery(response: BrokerResponse) -> None:
            dispatch(response)
            if isinstance(response, ProcessStdinDrained):
                accepted.set()

        broker_wires[broker].on_response = observe_delivery
        try:
            await _bounded(accepted.wait())
            assert not writing.done()
            probe = await _bounded(_spawn(broker, "print('independent', flush=True)"))
            assert probe.stdout is not None
            assert await _bounded(probe.stdout.read()) == b"independent\n"
            broker.signal_nowait(blocked.process_id, signal.SIGKILL, process_group=True)
            await _bounded(asyncio.shield(blocked.exited))
        finally:
            os.kill(blocked.pid, signal.SIGKILL) if not blocked.exited.done() else None
            writing.cancel()
            await asyncio.gather(writing, return_exceptions=True)


async def test_an_unread_output_pipe_backpressures_its_child(
    broker_wires,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with ProcessBroker.running() as broker:
        credits: list[ProcessOutputCredit] = []
        control = broker_wires[broker].forward_request

        def hold_credit(request: BrokerRequest) -> None:
            if isinstance(request, ProcessOutputCredit):
                credits.append(request)
            else:
                control(request)

        broker_wires[broker].on_request = hold_credit
        received = 0
        dispatch_output = broker_wires[broker].forward_response

        def observe_output(response: ProcessOutput) -> None:
            nonlocal received
            if (
                isinstance(response, ProcessOutput)
                and response.channel is ProcessOutputChannel.STDOUT
            ):
                received += len(base64.b64decode(response.data))
            dispatch_output(response)

        broker_wires[broker].on_response = observe_output
        child = await _spawn(
            broker,
            "import os; os.write(2, b'ready\\n'); "
            "data = b'x' * (4 * 1024 * 1024); "
            "os.write(1, data); os.write(2, b'written\\n')",
        )
        assert child.stdout is not None
        assert child.stderr is not None
        assert await _bounded(child.stderr.readline()) == b"ready\n"
        marker = asyncio.create_task(child.stderr.readline())
        try:
            prefix = await _bounded(
                child.stdout.readexactly(PROCESS_OUTPUT_WINDOW_BYTES)
            )
            probe = await _bounded(_spawn(broker, "pass"))
            await _bounded(asyncio.shield(probe.exited))
            assert received == PROCESS_OUTPUT_WINDOW_BYTES
            assert not marker.done()
            broker_wires[broker].on_request = control
            for credit in credits:
                control(credit)
            assert (
                len(prefix) + len(await _bounded(child.stdout.read()))
                == 4 * 1024 * 1024
            )
            assert await _bounded(marker) == b"written\n"
        finally:
            marker.cancel()
            await asyncio.gather(marker, return_exceptions=True)


@pytest.mark.parametrize("lose_broker", [False, True])
async def test_different_group_descendants_end_with_their_workload(
    lose_broker: bool,
) -> None:
    async with ProcessBroker.running() as broker:
        leader = await _spawn(
            broker,
            "import os, signal; "
            "pid = os.fork(); "
            "(os.setpgid(0, 0), print(os.getpid(), flush=True), signal.pause()) "
            "if pid == 0 else os.read(0, 1)",
        )
        assert leader.stdout is not None
        descendant_pid = int(await _bounded(leader.stdout.readline()))
        identity = capture_process_identity(descendant_pid)
        assert identity is not None
        try:
            if lose_broker:
                await _bounded(broker.kill_for_test())
                await asyncio.gather(leader.exited, return_exceptions=True)
            else:
                assert leader.stdin is not None
                leader.stdin.write(b"x")
                await leader.stdin.drain()
                await _bounded(asyncio.shield(leader.exited))
            assert not process_identity_still_alive(identity)
        finally:
            if process_identity_still_alive(identity):
                os.kill(descendant_pid, signal.SIGKILL)


@pytest.mark.parametrize("method", ["hard_kill", "reap"])
async def test_unconfirmed_release_remains_in_the_registry(
    method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        child = await registry.spawn(
            (
                sys.executable,
                "-c",
                "import signal; print('ready', flush=True); signal.pause()",
            ),
            kind=ManagedProcessKind.PROBE,
            stdout=asyncio.subprocess.PIPE,
            new_session=True,
        )
        assert child.stdout is not None
        assert await _bounded(child.stdout.readline()) == b"ready\n"
        if method == "hard_kill":
            monkeypatch.setattr(child, "signal", lambda number: None)
            await child.hard_kill(wait_timeout=0)
        else:
            await child.reap(wait_timeout=0)
        assert registry.live_identities() == (child.pid,)
        assert child.is_alive
        broker.signal_nowait(child.process_id, signal.SIGKILL, process_group=True)
        await _bounded(child.wait())


async def test_cancelled_spawn_joins_the_late_child_acknowledgement(
    broker_wires,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with ProcessBroker.running() as broker:
        acknowledged: asyncio.Future[ProcessSpawned] = (
            asyncio.get_running_loop().create_future()
        )
        dispatch = broker_wires[broker].forward_response

        def hold_spawn(response: BrokerResponse) -> None:
            if isinstance(response, ProcessSpawned):
                acknowledged.set_result(response)
            else:
                dispatch(response)

        broker_wires[broker].on_response = hold_spawn
        spawning = asyncio.create_task(_spawn(broker, "import signal; signal.pause()"))
        response = await _bounded(acknowledged)
        identity = capture_process_identity(response.pid)
        assert identity is not None
        try:
            spawning.cancel()
            asyncio.get_running_loop().call_soon(dispatch, response)
            with pytest.raises(asyncio.CancelledError):
                await _bounded(spawning)
            assert not process_identity_still_alive(identity)
        finally:
            if process_identity_still_alive(identity):
                os.kill(response.pid, signal.SIGKILL)


async def test_cancelled_readiness_releases_the_acquired_broker(
    broker_wires,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starting: asyncio.Future[ProcessBroker] = asyncio.get_running_loop().create_future()

    async def hold_readiness(broker, response):
        if isinstance(response, BrokerReady):
            starting.set_result(broker)
            await asyncio.get_running_loop().create_future()

    broker_wires.before_response = hold_readiness

    async def enter() -> None:
        async with ProcessBroker.running():
            pytest.fail("unreleased readiness gate")

    entering = asyncio.create_task(enter())
    broker = await _bounded(starting)
    identity = capture_process_identity(broker.pid)
    assert identity is not None
    try:
        entering.cancel()
        with pytest.raises(asyncio.CancelledError):
            await _bounded(entering)
        assert not process_identity_still_alive(identity)
    finally:
        if process_identity_still_alive(identity):
            os.kill(broker.pid, signal.SIGKILL)
        await broker_wires[broker].process.wait()


# Scheduler turns after a held-clock jump, so a timer the jump made due runs
# before the broker reads the readiness it was holding.
_TIMER_TURNS = 16


async def test_a_broker_whose_readiness_comes_late_still_starts(broker_wires) -> None:
    """A child slow to report readiness on a loaded machine is still starting."""

    async with AsyncExitStack() as stack:
        with held_loop_clock() as clock:

            async def late_readiness(_broker, response) -> None:
                if isinstance(response, BrokerReady):
                    # Far past what a loaded gate has taken, short of the backstop.
                    clock.advance(LAUNCH_BACKSTOP_SECONDS / 2)
                    for _ in range(_TIMER_TURNS):
                        await asyncio.sleep(0)

            broker_wires.before_response = late_readiness
            broker = await stack.enter_async_context(ProcessBroker.running())
        child = await _bounded(_spawn(broker, "print('started', flush=True)"))
        assert child.stdout is not None
        assert await _bounded(child.stdout.readline()) == b"started\n"
        assert (await _bounded(asyncio.shield(child.exited))).returncode == 0


async def test_a_broker_that_exits_before_readiness_fails_with_its_status(
    broker_wires,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The child's exit ends the start at once, named by its pid and status."""

    refusing = tmp_path / "refusing-interpreter"
    refusing.write_text("#!/bin/sh\necho 'refused to start' >&2\nexit 3\n")
    refusing.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(refusing))

    with pytest.raises(ProcessBrokerStartFailed) as raised:
        async with ProcessBroker.running():
            pytest.fail("a broker that exited before readiness started")

    [wire] = broker_wires.values()
    assert raised.value.pid == wire.process.pid
    assert raised.value.failure is BrokerStartFailure.EXITED
    assert raised.value.returncode == 3


async def test_a_broker_that_never_answers_fails_at_the_backstop(
    broker_wires,
) -> None:
    """A live, silent child is stopped by the backstop with one typed error."""

    with held_loop_clock() as clock:

        async def silent(_broker, response) -> None:
            if isinstance(response, BrokerReady):
                clock.advance(LAUNCH_BACKSTOP_SECONDS + 1.0)
                await asyncio.get_running_loop().create_future()

        broker_wires.before_response = silent
        with pytest.raises(ProcessBrokerStartFailed) as raised:
            async with ProcessBroker.running():
                pytest.fail("a broker that never reported readiness started")

    [wire] = broker_wires.values()
    assert raised.value.pid == wire.process.pid
    assert raised.value.failure is BrokerStartFailure.UNANSWERED
    assert wire.process.returncode is not None


@pytest.mark.parametrize("acknowledged", [False, True])
@pytest.mark.parametrize("cancel_spawn", [False, True])
async def test_broker_loss_owns_a_launcher_before_final_spawn_ack(
    broker_wires,
    tmp_path: Path,
    acknowledged: bool,
    cancel_spawn: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    effect = tmp_path / "effect"
    effect.write_text("unexecuted")
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    unobserved: list[ProcessBrokerLost] = []

    def observe_failure(
        loop: asyncio.AbstractEventLoop, context: dict[str, object]
    ) -> None:
        failure = context.get("exception")
        if isinstance(failure, ProcessBrokerLost):
            unobserved.append(failure)
        elif previous is None:
            loop.default_exception_handler(context)
        else:
            previous(loop, context)

    async def lose_unpublished_child() -> None:
        with monkeypatch.context():
            async with ProcessBroker.running() as broker:
                held: asyncio.Future[int] = loop.create_future()
                target_ready = asyncio.Event()
                dispatch = broker_wires[broker].forward_response

                def hold_ack(response: BrokerResponse) -> None:
                    if (
                        isinstance(response, ProcessSpawned)
                        if acknowledged
                        else isinstance(response, ProcessAcquired)
                    ):
                        held.set_result(response.pid)
                    else:
                        dispatch(response)
                        if (
                            isinstance(response, ProcessOutput)
                            and base64.b64decode(response.data) == b"ready\n"
                        ):
                            target_ready.set()

                broker_wires[broker].on_response = hold_ack
                code = f"import pathlib, signal; pathlib.Path({str(effect)!r}).write_text('executed'); print('ready', flush=True); signal.pause()"
                spawning = asyncio.create_task(_spawn(broker, code))
                pid = await _bounded(held)
                identity = capture_process_identity(pid)
                assert identity is not None
                if acknowledged:
                    await _bounded(target_ready.wait())
                if cancel_spawn:
                    spawning.cancel()
                await _bounded(broker.kill_for_test())
                await _bounded(wait_for_process_identity_exit(identity))
                if cancel_spawn:
                    with pytest.raises(asyncio.CancelledError):
                        await _bounded(spawning)
                else:
                    with pytest.raises(ProcessBrokerLost):
                        await _bounded(spawning)
                assert effect.read_text() == (
                    "executed" if acknowledged else "unexecuted"
                )

    loop.set_exception_handler(observe_failure)
    try:
        await lose_unpublished_child()
        gc.collect()
        assert unobserved == []
    finally:
        loop.set_exception_handler(previous)


@pytest.mark.parametrize("released_to_run", [False, True])
async def test_a_start_answered_too_late_is_ended_and_the_broker_keeps_serving(
    broker_wires, tmp_path: Path, released_to_run: bool
) -> None:
    effect = tmp_path / "effect"
    effect.write_text("unexecuted")
    withheld = ProcessSpawned if released_to_run else ProcessAcquired
    async with ProcessBroker.running() as broker:
        wire = broker_wires[broker]
        held: asyncio.Future[BrokerResponse] = (
            asyncio.get_running_loop().create_future()
        )
        ran = asyncio.Event()

        def hold_answer(response: BrokerResponse) -> None:
            if isinstance(response, withheld) and not held.done():
                held.set_result(response)
                return
            wire.forward_response(response)
            if isinstance(response, ProcessOutput):
                ran.set()

        wire.on_response = hold_answer
        with held_loop_clock() as clock:
            starting = asyncio.create_task(
                _spawn(
                    broker,
                    f"import pathlib, signal; "
                    f"pathlib.Path({str(effect)!r}).write_text('executed'); "
                    "print('ready', flush=True); signal.pause()",
                )
            )
            answer = await held
            if released_to_run:
                await ran.wait()
            identity = capture_process_identity(answer.pid)
            assert identity is not None
            clock.advance(LAUNCH_BACKSTOP_SECONDS + 1.0)
            with pytest.raises(ProcessStartUnanswered) as raised:
                await starting
        assert raised.value.may_have_run is released_to_run
        assert sys.executable in str(raised.value)
        assert ("may have run" in str(raised.value)) is released_to_run

        wire.forward_response(answer)
        await _bounded(wait_for_process_identity_exit(identity))
        assert effect.read_text() == ("executed" if released_to_run else "unexecuted")

        later = await _bounded(_spawn(broker, "print('independent', flush=True)"))
        assert later.stdout is not None
        assert await _bounded(later.stdout.read()) == b"independent\n"
        assert (await _bounded(asyncio.shield(later.exited))).returncode == 0
        assert identity not in broker.unreleased_identities()


@pytest.mark.parametrize("cancel_spawn", [False, True])
async def test_broker_loss_releases_unpublished_waiters_blocked_on_admission(
    broker_wires, monkeypatch: pytest.MonkeyPatch, cancel_spawn: bool
) -> None:
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    unobserved: list[ProcessBrokerLost] = []

    def observe_failure(
        loop: asyncio.AbstractEventLoop, context: dict[str, object]
    ) -> None:
        failure = context.get("exception")
        if isinstance(failure, ProcessBrokerLost):
            unobserved.append(failure)
        elif previous is None:
            loop.default_exception_handler(context)
        else:
            previous(loop, context)

    async def lose_blocked_admission() -> None:
        entered = asyncio.Event()
        spawning: asyncio.Task[BrokerSpawnedProcess] | None = None

        class ContestedQueue(asyncio.Queue[BrokerRequest]):
            async def put(self, item: BrokerRequest) -> None:
                if self.full():
                    entered.set()
                await super().put(item)

            def shutdown(self, immediate: bool = False) -> None:
                super().shutdown(immediate=immediate)
                if cancel_spawn and spawning is not None:
                    spawning.cancel()

        with monkeypatch.context():
            queue = ContestedQueue(maxsize=1)
            broker_wires.request_queue = queue
            async with ProcessBroker.running() as broker:
                queue.put_nowait(BrokerShutdown())
                spawning = asyncio.create_task(_spawn(broker, "pass"))
                await _bounded(entered.wait())
                await _bounded(broker.kill_for_test())
                if cancel_spawn:
                    with pytest.raises(asyncio.CancelledError):
                        await _bounded(spawning)
                else:
                    with pytest.raises(asyncio.QueueShutDown):
                        await _bounded(spawning)

    loop.set_exception_handler(observe_failure)
    try:
        await lose_blocked_admission()
        gc.collect()
        assert unobserved == []
    finally:
        loop.set_exception_handler(previous)


async def test_kill_completes_while_output_is_unread() -> None:
    async with ProcessBroker.running() as broker:
        child = await _spawn(
            broker,
            "import os; os.write(2, b'ready\\n'); os.write(1, b'x' * (4 * 1024 * 1024))",
        )
        assert child.stderr is not None
        assert await _bounded(child.stderr.readline()) == b"ready\n"
        broker.signal_nowait(child.process_id, signal.SIGKILL, process_group=True)
        outcome = await _bounded(asyncio.shield(child.exited))
        assert outcome.returncode == -signal.SIGKILL


@pytest.mark.parametrize("method", ["readline", "readuntil"])
async def test_long_lines_release_or_preserve_their_consumed_output_credit(
    method: str,
) -> None:
    async with ProcessBroker.running() as broker:
        size = PROCESS_OUTPUT_WINDOW_BYTES * 2
        child = await _spawn(
            broker, f"import os; os.write(1, b'x' * {size} + b'\\ntail')"
        )
        assert child.stdout is not None
        if method == "readline":
            with pytest.raises(ValueError):
                await _bounded(child.stdout.readline())
        else:
            with pytest.raises(asyncio.LimitOverrunError):
                await _bounded(child.stdout.readuntil())
        remainder = await _bounded(child.stdout.read())
        assert remainder.endswith(b"\ntail")
        if method == "readuntil":
            assert len(remainder) == size + 5
        else:
            assert len(remainder) < size + 5


async def test_cancelled_exact_read_preserves_bytes_without_duplicate_credit(
    broker_wires,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with ProcessBroker.running() as broker:
        consumed = asyncio.Event()
        control = broker_wires[broker].forward_request

        def observe_credit(request: BrokerRequest) -> None:
            control(request)
            if (
                isinstance(request, ProcessOutputCredit)
                and request.channel is ProcessOutputChannel.STDOUT
            ):
                consumed.set()

        broker_wires[broker].on_request = observe_credit
        child = await _spawn(
            broker,
            "import os; os.write(1, b'a' * 8192); os.read(0, 1); os.write(1, b'b' * 8192)",
        )
        assert child.stdout is not None
        reading = asyncio.create_task(child.stdout.readexactly(16384))
        await _bounded(consumed.wait())
        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        assert child.stdin is not None
        child.stdin.write(b"x")
        await child.stdin.drain()
        assert await _bounded(child.stdout.read()) == b"a" * 8192 + b"b" * 8192


async def test_launch_environment_code_runs_only_after_host_confirmation(
    broker_wires,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = tmp_path / "effect"
    marker.write_text("unexecuted")
    (tmp_path / "sitecustomize.py").write_text(
        f"from pathlib import Path; Path({str(marker)!r}).write_text('executed')"
    )
    async with ProcessBroker.running() as broker:
        held: asyncio.Future[ProcessAcquired] = (
            asyncio.get_running_loop().create_future()
        )
        dispatch = broker_wires[broker].forward_response

        def hold_acquisition(response: BrokerResponse) -> None:
            if isinstance(response, ProcessAcquired):
                held.set_result(response)
            else:
                dispatch(response)

        broker_wires[broker].on_response = hold_acquisition
        environment = subprocess_environment()
        environment["PYTHONPATH"] = str(tmp_path)
        spawning = asyncio.create_task(
            broker.spawn(
                (sys.executable, "-c", "print('ready', flush=True)"),
                process_kind=ManagedProcessKind.PROBE,
                cwd=None,
                env=environment,
                stdin=ProcessStreamMode.DEVNULL,
                stdout=ProcessStreamMode.PIPE,
                stderr=ProcessStreamMode.PIPE,
                new_session=True,
                inherited_descriptors=(),
            )
        )
        acquired = await _bounded(held)
        assert marker.read_text() == "unexecuted"
        dispatch(acquired)
        child = await _bounded(spawning)
        assert child.stdout is not None
        assert await _bounded(child.stdout.readline()) == b"ready\n"
        assert marker.read_text() == "executed"


async def test_partial_descriptor_acquisition_releases_every_acquired_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with ProcessBroker.running() as broker:
        real_dup = os.dup
        acquired: list[int] = []

        def fail_second_dup(descriptor: int) -> int:
            if acquired:
                raise OSError("injected descriptor exhaustion")
            duplicate = real_dup(descriptor)
            acquired.append(duplicate)
            return duplicate

        with monkeypatch.context() as patch:
            patch.setattr(os, "dup", fail_second_dup)
            with pytest.raises(OSError, match="injected descriptor exhaustion"):
                await broker.spawn(
                    ("/usr/bin/true",),
                    process_kind=ManagedProcessKind.PROBE,
                    cwd=None,
                    env=None,
                    stdin=ProcessStreamMode.DEVNULL,
                    stdout=ProcessStreamMode.DEVNULL,
                    stderr=ProcessStreamMode.DEVNULL,
                    new_session=True,
                    inherited_descriptors=(0, 1),
                )
        for descriptor in acquired:
            with pytest.raises(OSError):
                os.fstat(descriptor)
        probe = await _bounded(_spawn(broker, "pass"))
        assert (await _bounded(asyncio.shield(probe.exited))).returncode == 0


async def test_constructor_failure_reaps_the_acquired_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processes: list[asyncio.subprocess.Process] = []

    def fail_construction(
        self: ProcessBroker,
        process: asyncio.subprocess.Process,
        descriptor_socket: object,
        on_lost: object = None,
    ) -> None:
        processes.append(process)
        raise RuntimeError("injected construction failure")

    monkeypatch.setattr(ProcessBroker, "__init__", fail_construction)
    with pytest.raises(RuntimeError, match="injected construction failure"):
        async with ProcessBroker.running():
            pytest.fail("construction failed before yield")
    assert len(processes) == 1
    assert processes[0].returncode is not None


async def test_host_death_releases_the_brokers_supported_sessions() -> None:
    child_code = "import os, signal; pid=os.fork(); (os.setpgid(0, 0), print(os.getpid(), flush=True), signal.pause()) if pid == 0 else signal.pause()"
    owner_code = f"""
import asyncio, sys
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.process.protocol import ManagedProcessKind, ProcessStreamMode
async def main():
    async with ProcessBroker.running() as broker:
        child = await broker.spawn((sys.executable, '-c', {child_code!r}), process_kind=ManagedProcessKind.PROBE, cwd=None, env=None, stdin=ProcessStreamMode.DEVNULL, stdout=ProcessStreamMode.PIPE, stderr=ProcessStreamMode.DEVNULL, new_session=True, inherited_descriptors=())
        line = await child.stdout.readline()
        print(broker.pid, int(line), flush=True)
        await asyncio.Future()
asyncio.run(main())
"""
    owner = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        owner_code,
        stdout=asyncio.subprocess.PIPE,
        env=subprocess_environment(),
    )
    identities = []
    try:
        assert owner.stdout is not None
        broker_pid, descendant_pid = map(
            int, (await _bounded(owner.stdout.readline())).split()
        )
        for pid in (broker_pid, descendant_pid):
            identity = capture_process_identity(pid)
            assert identity is not None
            identities.append(identity)
        owner.kill()
        await _bounded(owner.wait())
        for identity in identities:
            await _bounded(wait_for_process_identity_exit(identity))
            assert not process_identity_still_alive(identity)
    finally:
        if owner.returncode is None:
            owner.kill()
            await owner.wait()
        for identity in reversed(identities):
            if process_identity_still_alive(identity):
                os.kill(identity.pid, signal.SIGKILL)


async def test_broker_close_deadline_does_not_wait_for_a_cancel_resistant_reader(
    broker_wires,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with ProcessBroker.running() as broker:
        release = asyncio.Event()
        started = asyncio.Event()
        readers: list[asyncio.Task] = []

        async def held_reader(line):
            readers.append(asyncio.current_task())
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return line

        broker_wires[broker].stderr.before_line = held_reader
        broker_wires[broker].stderr.source.feed_data(b"held stderr\n")
        await _bounded(started.wait())
        try:
            # product-budget: the broker close deadline is the behaviour under test
            await _bounded(broker.aclose(timeout=0.01))
            assert not readers[0].done()
        finally:
            release.set()
            await _bounded(readers[0])


pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.shell"),
]


class _WireReader:
    """A lossless controllable peer on the broker's public pipe boundary."""

    def __init__(self, source, wire, before_response):
        self.source = source
        self.wire = wire
        self.before_response = before_response
        self.before_line = None

    async def read(self, count=-1):
        return await self.source.read(count)

    async def readline(self):
        if self.wire is None:
            line = await self.source.readline()
            if self.before_line is not None:
                return await self.before_line(line)
            return line
        while True:
            source = asyncio.create_task(self.source.readline())
            delivered = asyncio.create_task(self.wire.responses.get())
            try:
                done, _ = await asyncio.wait(
                    (source, delivered), return_when=asyncio.FIRST_COMPLETED
                )
                if delivered in done:
                    # Preserve a concurrently read frame before returning the injected one.
                    if source.done() and not source.cancelled() and source.result():
                        response = BROKER_RESPONSE_ADAPTER.validate_json(
                            source.result()
                        )
                        self.wire.on_response(response)
                    return delivered.result().model_dump_json().encode() + b"\n"
                line = source.result()
                if not line:
                    return line
                response = BROKER_RESPONSE_ADAPTER.validate_json(line)
                if self.before_response is not None:
                    await self.before_response(self.wire.broker, response)
                self.wire.on_response(response)
            finally:
                for task in (source, delivered):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(source, delivered, return_exceptions=True)


class _WireWriter:
    def __init__(self, source, wire):
        self.source = source
        self.wire = wire

    def write(self, data):
        self.wire.on_request(BROKER_REQUEST_ADAPTER.validate_json(data))

    async def drain(self):
        await self.source.drain()

    def close(self):
        self.source.close()

    async def wait_closed(self):
        await self.source.wait_closed()


class _BrokerWire:
    def __init__(self, broker, process, before_response):
        self.broker = broker
        self.process = process
        self.writer = process.stdin
        self.responses = asyncio.Queue()
        self.on_response = self.forward_response
        self.on_request = self.forward_request
        self.stdout = _WireReader(process.stdout, self, before_response)
        self.stderr = _WireReader(process.stderr, None, None)
        process.stdout = self.stdout
        process.stderr = self.stderr
        process.stdin = _WireWriter(self.writer, self)

    def forward_response(self, response):
        self.responses.put_nowait(response)

    def forward_request(self, request):
        self.writer.write(request.model_dump_json().encode() + b"\n")


class _BrokerWires(dict):
    before_response = None
    request_queue = None


@pytest.fixture
def broker_wires(monkeypatch):
    wires = _BrokerWires()
    initialize = ProcessBroker.__init__
    queue_type = asyncio.Queue

    def initialize_broker(broker, process, descriptor_socket, on_lost=None):
        wire = _BrokerWire(broker, process, wires.before_response)
        wires[broker] = wire
        if wires.request_queue is None:
            initialize(broker, process, descriptor_socket, on_lost)
            return

        class ProvidedQueue(queue_type):
            def __new__(cls, *args, **kwargs):
                return wires.request_queue

        with monkeypatch.context() as construction:
            construction.setattr(asyncio, "Queue", ProvidedQueue)
            initialize(broker, process, descriptor_socket, on_lost)

    monkeypatch.setattr(ProcessBroker, "__init__", initialize_broker)
    return wires


@pytest.mark.parametrize("owner_hears_loss", [True, False])
async def test_a_killed_broker_reports_its_loss_and_refuses_later_spawns(
    owner_hears_loss: bool,
) -> None:
    losses: list[ProcessBrokerLost] = []
    exits: list[tuple[str, object, object, object]] = []
    sink = logger.add(
        lambda message: exits.append(
            (
                message.record["level"].name,
                message.record["extra"]["broker_pid"],
                message.record["extra"]["returncode"],
                message.record["extra"]["host_restarts"],
            )
        ),
        level="ERROR",
        filter=lambda record: "broker_pid" in record["extra"],
    )
    try:
        async with ProcessBroker.running(
            on_lost=losses.append if owner_hears_loss else None
        ) as broker:
            live = await _bounded(_spawn(broker, "import time; time.sleep(60)"))
            # Killed from outside, as the operating system or a person would.
            os.kill(broker.pid, signal.SIGKILL)

            # The loss fails live work only after the exit line and the owner's
            # report, so the live child's failure orders both observations.
            with pytest.raises(ProcessBrokerLost):
                await _bounded(asyncio.shield(live.exited))
            with pytest.raises(ProcessBrokerLost):
                await _spawn(broker, "pass")
            broker_pid = broker.pid
    finally:
        logger.remove(sink)

    assert exits == [("ERROR", broker_pid, -signal.SIGKILL, owner_hears_loss)]
    assert len(losses) == (1 if owner_hears_loss else 0)
    assert all(isinstance(failure, ProcessBrokerLost) for failure in losses)


async def test_work_refused_by_an_unreported_lost_broker_restarts_the_host_once() -> (
    None
):
    clock = ShutdownClock()
    requests: list[ProcessBrokerLost] = []

    def report(refusal: ProcessBrokerLost) -> None:
        requests.append(refusal)
        clock.restart_on_broker_refusal(refusal)

    # The broker has no loss owner, so only the registry's refusal reaches the
    # Host's clock: the fallback when the broker's own report never arrives.
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker, on_refused=report)
        await _bounded(broker.kill_for_test())
        assert clock.restart is None
        for _scheduled_wake in range(3):
            with pytest.raises(ProcessBrokerLost):
                await registry.spawn(
                    (sys.executable, "-c", "pass"),
                    kind=ManagedProcessKind.PROBE,
                    env=subprocess_environment(),
                )

    assert len(requests) == 1
    assert clock.restart is not None
    assert clock.restart.reason is HostRestartReason.PROCESS_BROKER_LOST
    assert clock.provider_stop.is_set()


async def test_work_refused_while_the_host_stops_asks_for_no_restart() -> None:
    clock = ShutdownClock()
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker, on_refused=clock.restart_on_broker_refusal)
        clock.mark()
        await _bounded(broker.aclose())
        with pytest.raises(ProcessBrokerLost):
            await registry.spawn(
                (sys.executable, "-c", "pass"),
                kind=ManagedProcessKind.PROBE,
                env=subprocess_environment(),
            )

    assert clock.restart is None
