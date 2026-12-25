"""A Host holding more than 1024 open descriptors still runs Steps and shells.

`select()` cannot watch a descriptor numbered 1024 or above. A Host with many
Contexts open holds that many, so every wait on a Host descriptor must work at
any descriptor number.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import resource
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from multiprocessing.sharedctypes import Synchronized
from pathlib import Path

import anyio
import psutil
import pytest
from helpers.context_completion import observe_context_completion
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
    execute_agent_program,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.context import ContextExecutionStatus
from perdura.app.code_run_submission import MAX_CODE_WAIT_SECONDS
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId

pytestmark = pytest.mark.contract_family("runtime.sandbox")

# Past select()'s FD_SETSIZE, with room for the descriptors the Host opens.
_HELD_DESCRIPTORS = 1100
# Preserve the many-Context workload as well as the descriptor boundary.
_CONTEXTS = 24
# The cache holds a lease once per process and the module loader once more.
_LEASE_HOLDS_PER_PROCESS = 2
# Descriptors settle when the sandboxes finish tearing down, which under load
# is not a fixed duration: the poll returns as soon as they have, and this is
# only the backstop for a lease that never settles.
_LEASE_SETTLE_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS
_LEASE_POLL_SECONDS = 0.1
_IDLE_RECLAIM_SECONDS = 1.0

_RUN_SHELL = execute_python_turn(
    "Run one shell command.",
    """session = await shell.new_session()
spawned = session.spawn(["python", "-c", "print('shell ran')"])
completed = await spawned
await session.close()
report = {"stdout": completed["stdout"].strip()}
"""
    + written_report_return(),
)

# Many Contexts start their sandboxes at once, so how long a Step takes is the
# machine's, and a Step that runs out of time ends before its later calls. The
# program binds each name once, so the next Step continues where the last one
# stopped; a get that is not ready parks the Run until the command finishes.
# Scripted turns are served in request order across Contexts, so every turn is
# this one program, and the queue holds several for each Context. The ones a
# Context does not need stay unserved.
_ACROSS_STEPS_CODE = """try:
    session
except NameError:
    session = await shell.new_session()
try:
    spawned
except NameError:
    spawned = session.spawn(["python", "-c", "print('shell ran')"])
completed = await spawned
await session.close()
report = {"stdout": completed["stdout"].strip()}
""" + written_report_return()
# A CodeRun still running when the call's window ends wakes the model once more
# when it settles. The call therefore waits as long as the code tool allows.
_RUN_SHELL_ACROSS_STEPS = ExecutePythonTurn(
    "Run one shell command and read it once it has finished.",
    _ACROSS_STEPS_CODE,
    raw_arguments=json.dumps(
        {"code": _ACROSS_STEPS_CODE, "wait": MAX_CODE_WAIT_SECONDS}
    ),
)
_TURNS_PER_CONTEXT = 4


@contextmanager
def _soft_open_file_limit(limit: int) -> Iterator[None]:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@contextmanager
def _descriptors_held(count: int) -> Iterator[None]:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = count + 1024
    if soft != resource.RLIM_INFINITY and soft < wanted:
        raised = wanted if hard == resource.RLIM_INFINITY else min(wanted, hard)
        resource.setrlimit(resource.RLIMIT_NOFILE, (raised, hard))
    held = [os.open(os.devnull, os.O_RDONLY) for _ in range(count)]
    try:
        assert max(held) >= 1024
        yield
    finally:
        for descriptor in held:
            os.close(descriptor)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.anyio
async def test_a_step_and_a_shell_run_past_descriptor_1024(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir()
    with _descriptors_held(_HELD_DESCRIPTORS):
        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(_RUN_SHELL,),
        ) as (client, _inference):
            run = await execute_agent_program(
                client,
                "run a shell command with many descriptors open",
                permissions=owned_context_permissions(),
            )
            assert context_execution_status(run.state) is ContextExecutionStatus.IDLE, (
                run.error
            )
            report = await read_written_json_object(
                store_root, ContextId(run.context_id), context="shell report"
            )
            assert report["stdout"] == "shell ran"


@pytest.mark.anyio
async def test_many_contexts_run_at_once_from_a_launchd_limit(tmp_path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    # Earlier tests legitimately retain process-lifetime cache leases. A fresh
    # launchd process must not inherit that worker's descriptor budget.
    with _descriptors_held(_HELD_DESCRIPTORS):
        advances = context.Value("i", 0)
        process = context.Process(
            target=_run_from_launchd_limit, args=(tmp_path, advances)
        )
        process.start()
        try:
            # The child takes as long as its work does. It is given up only
            # when a whole window passes without it advancing; the window is
            # longer than the child's own, so the child reports first.
            seen = -1
            while process.is_alive() and advances.value != seen:
                seen = advances.value
                await anyio.to_thread.run_sync(
                    process.join, 1.5 * RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
            assert process.exitcode == 0, f"exit={process.exitcode} advances={seen}"
        finally:
            if process.is_alive():
                process.kill()
            await anyio.to_thread.run_sync(process.join)
            process.close()


def _run_from_launchd_limit(tmp_path: Path, advances: Synchronized[int]) -> None:
    with pytest.MonkeyPatch.context() as monkeypatch:
        with _soft_open_file_limit(256):
            anyio.run(_run_many_contexts, tmp_path, monkeypatch, advances)


def _open_lock_files() -> Counter[str]:
    return Counter(
        opened.path
        for opened in psutil.Process().open_files()
        if opened.path.endswith(".lock")
    )


async def _package_lease_holds() -> Counter[str]:
    """Return the lock-file descriptors once none exceeds a process's own holds.

    A leak of one lease per Context never settles, so the bound still fails it.
    """

    leases = _open_lock_files()
    with anyio.move_on_after(_LEASE_SETTLE_SECONDS):
        while leases and max(leases.values()) > _LEASE_HOLDS_PER_PROCESS:
            await anyio.sleep(_LEASE_POLL_SECONDS)
            leases = _open_lock_files()
    return leases


# Every Context of the burst shares one machine, so the last one finishes after
# the others' work, however long that takes there. The burst is bounded by its
# progress instead: it fails once no Context advances within the backstop.
# A Context advances when it is created, parks or reports, and also with each
# Step it starts: on a loaded machine every Context crosses several Steps before
# its command finishes, and with the machine shared fairly none may park for
# minutes while all of them keep taking turns.
_PARKED = frozenset({ContextExecutionStatus.IDLE, ContextExecutionStatus.WAITING})
_PROGRESS_POLL_SECONDS = 0.5


class _Progress:
    """When any Context of the burst last advanced."""

    def __init__(self, advances: Synchronized[int]) -> None:
        self._advanced = anyio.Event()
        self._advances = advances

    def advance(self) -> None:
        with self._advances.get_lock():
            self._advances.value += 1
        self._advanced.set()
        self._advanced = anyio.Event()

    async def watch(self, unfinished: Callable[[], list[int]]) -> None:
        while unfinished():
            advanced = self._advanced
            with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await advanced.wait()
            if not advanced.is_set():
                raise AssertionError(
                    f"no Context advanced within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                    f"unfinished={unfinished()}"
                )


async def _run_many_contexts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, advances: Synchronized[int]
) -> None:
    assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] == 256
    store_root = tmp_path / "instance"
    store_root.mkdir()
    # An idle CodeRun process stays resident until it is reclaimed; reclaim
    # it soon after its code, so the descriptors it holds settle in the test.
    write_runtime_overlay(
        store_root,
        {"residency": {"code_idle_reclaim_seconds": _IDLE_RECLAIM_SECONDS}},
    )
    reports: dict[int, object] = {}
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_RUN_SHELL_ACROSS_STEPS,) * (_TURNS_PER_CONTEXT * _CONTEXTS),
    ) as (client, inference):
        assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] > 256

        progress = _Progress(advances)

        def _unfinished() -> list[int]:
            return sorted(set(range(_CONTEXTS)) - set(reports))

        async def _count_turns() -> None:
            # Each Step a Context starts asks the scripted model for its turn.
            served = inference.request_count
            while _unfinished():
                await anyio.sleep(_PROGRESS_POLL_SECONDS)
                if inference.request_count != served:
                    served = inference.request_count
                    progress.advance()

        async def _run(index: int) -> None:
            created = await create_agent_context(
                client,
                f"run shell command {index}",
                permissions=owned_context_permissions(),
            )
            progress.advance()
            parked = await observe_context_completion(
                client, SdkContextId(created.context_id)
            )
            assert context_execution_status(parked.state) in _PARKED, parked
            assert parked.error is None, parked
            progress.advance()
            # The Context reads idle or waiting after its first Step parks, so
            # the report exists once the woken Run has read the command.
            while True:
                try:
                    report = await read_written_json_object(
                        store_root,
                        ContextId(created.context_id),
                        context="shell report",
                    )
                except AssertionError:
                    await anyio.sleep(_LEASE_POLL_SECONDS)
                else:
                    break
            reports[index] = report["stdout"]
            progress.advance()

        async with anyio.create_task_group() as group:
            for index in range(_CONTEXTS):
                group.start_soon(_run, index)
            group.start_soon(_count_turns)
            group.start_soon(progress.watch, _unfinished)
        # Open Contexts share each package lease: a lock file is held by the
        # cache and at most once more by the module loader, not once per Context.
        # A sandbox that is still tearing down also holds a read-only descriptor
        # of every source it was launched with, lock files included, until it
        # closes; that is not a lease, so wait for the descriptors to settle.
        leases = await _package_lease_holds()
        progress.advance()
        assert leases
        assert max(leases.values()) <= _LEASE_HOLDS_PER_PROCESS, leases
    assert reports == dict.fromkeys(range(_CONTEXTS), "shell ran")
