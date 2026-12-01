"""Contract tests for the single process authority (ManagedProcess + ProcessRegistry).

These exercise real subprocesses through the public API only — no internal mocks.
They state the invariants the three former spawn/teardown implementations all
shared, so any owner delegating here inherits identical behaviour.
"""

from __future__ import annotations

import asyncio
import sys
import threading

import anyio
import anyio.lowlevel
import pytest
from helpers.held_loop_clock import held_loop_clock
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)

_PYTHON = sys.executable
# Hang cap only: a SIGKILLed child is reaped in milliseconds of real time.
_REAP_HANG_CAP_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS


async def _spawn_sleep(
    seconds: float,
    *,
    registry: ProcessRegistry,
    new_session: bool = False,
) -> ManagedProcess:
    return await ManagedProcess.spawn(
        (_PYTHON, "-c", f"import time; time.sleep({seconds})"),
        kind=ManagedProcessKind.COMPUTE,
        new_session=new_session,
        registry=registry,
    )


async def _spawn_deaf_to_sigterm(
    seconds: float,
    *,
    registry: ProcessRegistry,
) -> ManagedProcess:
    """A real child that blocks SIGTERM before signalling readiness.

    Blocking (not ignoring) means the signal is queued rather than acted on,
    so this child cannot exit early from it by any exec- or libc-level
    default the way an ignore disposition might. The readiness handshake
    removes the interpreter-startup race a caller would otherwise run against
    the moment it sends a signal: SIGTERM is provably already blocked before
    ``terminate()`` is ever called. SIGKILL is unblockable, so cleanup with
    ``hard_kill`` still works.
    """
    process = await ManagedProcess.spawn(
        (
            _PYTHON,
            "-c",
            "import signal, time; "
            "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM}); "
            "print('ready', flush=True); "
            f"time.sleep({seconds})",
        ),
        kind=ManagedProcessKind.COMPUTE,
        stdout=asyncio.subprocess.PIPE,
        registry=registry,
    )
    assert process.stdout is not None
    announced = await process.stdout.readline()
    assert announced.strip() == b"ready", announced
    return process


async def test_spawn_then_wait_returns_exit_code(
    process_registry: ProcessRegistry,
) -> None:
    process = await ManagedProcess.spawn(
        (_PYTHON, "-c", "raise SystemExit(0)"),
        kind=ManagedProcessKind.COMPUTE,
        registry=process_registry,
    )
    returncode = await process.wait()
    assert returncode == 0
    assert process.returncode == 0
    await process.finalize()


async def test_communicate_captures_streams(process_registry: ProcessRegistry) -> None:
    process = await ManagedProcess.spawn(
        (_PYTHON, "-c", "import sys; sys.stdout.write('out'); sys.stderr.write('err')"),
        kind=ManagedProcessKind.COMPUTE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        registry=process_registry,
    )
    output = await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    assert output.stdout == b"out"
    assert output.stderr == b"err"
    assert output.returncode == 0
    await process.finalize()


async def test_a_child_that_ignores_sigterm_is_reaped_within_one_interval(
    process_registry: ProcessRegistry,
) -> None:
    """TERM, KILL and the confirmed reap share one grace, not two.

    The loop clock is held and moved to just short of the grace. A terminate
    that sends KILL inside its one grace then reaps the child on its real exit
    with no further loop time; one that waited a whole grace for TERM, or
    armed a second grace for the reap, never gets the time it waits for.
    """

    grace_s = 0.4
    # The child outlives the hang cap, so only a KILL can end it in time.
    process = await _spawn_deaf_to_sigterm(
        _REAP_HANG_CAP_SECONDS * 10, registry=process_registry
    )
    terminated = threading.Event()

    async def _terminate() -> None:
        try:
            await process.terminate(grace_s=grace_s)
        finally:
            terminated.set()

    with held_loop_clock() as clock:
        async with anyio.create_task_group() as group:
            group.start_soon(_terminate)
            await anyio.lowlevel.checkpoint()
            clock.advance(grace_s * 0.99)
            settled = await anyio.to_thread.run_sync(
                terminated.wait, _REAP_HANG_CAP_SECONDS
            )
            if not settled:
                group.cancel_scope.cancel()

    assert settled, "terminate needed loop time past its one grace"
    assert not process.is_alive
    assert process_registry.live_identities() == ()


async def test_terminate_stops_long_running_process(
    process_registry: ProcessRegistry,
) -> None:
    process = await _spawn_sleep(30.0, registry=process_registry)
    assert process.is_alive
    returncode = await process.terminate(grace_s=2.0)
    assert returncode is not None
    assert not process.is_alive


async def test_hard_kill_stops_long_running_process(
    process_registry: ProcessRegistry,
) -> None:
    process = await _spawn_sleep(30.0, registry=process_registry)
    returncode = await process.hard_kill(
        wait_timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    assert returncode is not None
    assert not process.is_alive


async def test_terminate_is_idempotent_after_natural_exit(
    process_registry: ProcessRegistry,
) -> None:
    process = await ManagedProcess.spawn(
        (_PYTHON, "-c", "raise SystemExit(3)"),
        kind=ManagedProcessKind.COMPUTE,
        registry=process_registry,
    )
    assert await process.wait() == 3
    # terminate / finalize after exit must not raise and must stay consistent.
    assert await process.terminate(grace_s=1.0) == 3
    await process.finalize()
    assert process.returncode == 3


async def test_new_session_terminate_stops_process(
    process_registry: ProcessRegistry,
) -> None:
    process = await _spawn_sleep(30.0, registry=process_registry, new_session=True)
    returncode = await process.terminate(grace_s=2.0)
    assert returncode is not None
    assert not process.is_alive


async def test_registry_unregisters_on_finalize(
    process_registry: ProcessRegistry,
) -> None:
    registry = process_registry
    process = await ManagedProcess.spawn(
        (_PYTHON, "-c", "raise SystemExit(0)"),
        kind=ManagedProcessKind.COMPUTE,
        registry=registry,
    )
    assert registry.live_count == 1
    await process.wait()
    await process.finalize()
    assert registry.live_count == 0


async def test_registry_shutdown_all_terminates_every_live_process(
    process_registry: ProcessRegistry,
) -> None:
    registry = process_registry
    processes = [await _spawn_sleep(30.0, registry=registry) for _ in range(3)]
    assert registry.live_count == 3
    await registry.shutdown_all(grace_s=2.0)
    assert registry.live_count == 0
    for process in processes:
        assert not process.is_alive


async def test_shutdown_all_names_every_confirmed_dead_process_as_released(
    process_registry: ProcessRegistry,
) -> None:
    """The happy path: every pid disappears from the live-identity report."""

    registry = process_registry
    processes = [await _spawn_sleep(30.0, registry=registry) for _ in range(2)]
    pids = {process.pid for process in processes}
    assert set(registry.live_identities()) == pids
    await registry.shutdown_all(grace_s=2.0)
    assert registry.live_identities() == ()


async def test_terminate_cut_short_leaves_the_process_registered_and_named(
    process_registry: ProcessRegistry,
) -> None:
    """A shared budget that runs out mid-terminate must not forget the pid.

    ``terminate()`` now finalizes (and so unregisters) only once the process
    is confirmed no longer alive -- see ``ManagedProcess.terminate``. Cutting
    the call off with an external deadline before that confirmation must
    therefore leave the process visible to ``live_identities()`` rather than
    silently dropping it, which is what a bounded shutdown's "what did not
    release" statement depends on.
    """

    registry = process_registry
    process = await _spawn_deaf_to_sigterm(30.0, registry=registry)
    with anyio.move_on_after(0.05) as scope:
        await process.terminate(grace_s=5.0)
    assert scope.cancel_called
    assert registry.live_identities() == (process.pid,)
    assert process.is_alive
    # Clean up for real so the fixture's own teardown has nothing left to do.
    await process.hard_kill(wait_timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    await process.finalize()


async def test_shutdown_all_cut_by_a_deadline_does_not_raise_cancelled(
    process_registry: ProcessRegistry,
) -> None:
    """The Host bounds shutdown_all with move_on_after(..., shield=True).

    A step cut by that shared deadline must return without raising
    CancelledError and must still name every process it did not confirm
    exited.
    """

    registry = process_registry
    process = await _spawn_deaf_to_sigterm(30.0, registry=registry)
    with anyio.move_on_after(0.05, shield=True) as scope:
        await registry.shutdown_all(grace_s=5.0)
    assert scope.cancel_called
    assert registry.live_identities() == (process.pid,)
    assert process.is_alive
    await process.hard_kill(wait_timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    await process.finalize()


async def test_shutdown_all_does_not_raise_a_child_cancelled_error(
    process_registry: ProcessRegistry,
) -> None:
    """A foreign CancelledError from one terminate must not escape shutdown_all.

    asyncio.gather can leak that exception through the Host's shielded
    move_on_after even with return_exceptions=True, while another live
    process is still being waited on. The waiting process stays named.
    """

    registry = process_registry
    waiting = await _spawn_deaf_to_sigterm(30.0, registry=registry)
    cancelling = await _spawn_deaf_to_sigterm(30.0, registry=registry)

    async def raise_cancelled(*, grace_s: float) -> int | None:
        raise asyncio.CancelledError()

    cancelling.terminate = raise_cancelled
    try:
        with anyio.move_on_after(1.0, shield=True):
            await registry.shutdown_all(grace_s=5.0)
        assert waiting.pid in registry.live_identities()
        assert waiting.is_alive
    finally:
        await waiting.hard_kill(wait_timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        await waiting.finalize()
        await cancelling.hard_kill(wait_timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        await cancelling.finalize()


@settings(
    max_examples=15,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(register_extra=st.integers(min_value=0, max_value=3), unreg_twice=st.booleans())
async def test_registry_register_unregister_idempotent(
    process_registry: ProcessRegistry, register_extra: int, unreg_twice: bool
) -> None:
    registry = process_registry
    process = await ManagedProcess.spawn(
        (_PYTHON, "-c", "raise SystemExit(0)"),
        kind=ManagedProcessKind.COMPUTE,
        registry=registry,
    )
    for _ in range(register_extra):
        registry.register(process)
    # Duplicate registration must not multiply the live count (set semantics).
    assert registry.live_count == 1
    await process.wait()
    registry.unregister(process)
    if unreg_twice:
        registry.unregister(process)
    assert registry.live_count == 0
    await process.finalize()


pytestmark = pytest.mark.asyncio(loop_scope="session")
