"""A workspace Personal opened resumes its shell and its recurring wait after a kill.

Personal hands a task to a workspace, which registers an hourly timer, waits
on it with an open Work item, starts a long shell command and parks. The Host
is killed while that command runs. The restarted Host reopens the workspace
with its current state only. The killed command settles as an unknown outcome
and its readiness wakes the workspace, whose Step runs a new shell command;
then the timer's next firing wakes it again on the same wait.

The schedule clock is held by the test after the restart, the way the timer
tests hold it: the next firing happens when the test moves the clock to its
due time.
"""

from __future__ import annotations

import asyncio
from multiprocessing.connection import Connection
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, OccurredAt, OperationId
from pydantic import BaseModel, ConfigDict

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_GOAL = "Keep the reading list checked every hour"

_WAIT_AND_START_THE_SHELL = execute_python_turn(
    "Checking the list hourly while a long command runs, then parking.",
    """hourly = await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=24),
    action=events.action.msg(text="Check the reading list."),
)
item = await work.create("Keep the reading list", done_when="The list is kept.")
await item.start()
await item.wait(hourly)
session = await shell.new_session()
long_command = await session.spawn(["sleep", "3600"])
await suspend()""",
)

_RUN_A_NEW_COMMAND = execute_python_turn(
    "The long command ended; running a new one and parking again.",
    """session = await shell.new_session()
await (await session.spawn(["bash", "-c", "printf resumed"])).get()
await suspend()""",
)

_PARK_AGAIN = execute_python_turn("The hourly check fired; parking.", "await suspend()")


class _Parked(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: ContextId
    shell_operation_id: OperationId
    next_step_seq: int


def _shell_operation(state: ContextState):
    """The long command's invocation: its parked Step is its Run's latest."""

    return next(
        (
            operation
            for operation in state.current_operations.operations
            if operation.request.name == "shell.invocation"
        ),
        None,
    )


def _parked(state: ContextState) -> bool:
    return (
        bool(state.runs)
        and state.runs[-1].phase is RunPhase.WAITING
        and not state.has_active_step()
    )


def _waiting(state: ContextState) -> bool:
    """Parked on the hourly wait, which its next firing satisfies."""

    return _parked(state) and any(
        item.active_wait is not None for item in state.work.items
    )


def _children(host: LaneHost, parent_id: str) -> set[str]:
    directory = host_server_state(host.app).services.runtime.state.contexts
    return {
        str(entry.intent.context_id)
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    }


def _park_with_a_running_shell(root: Path, connection: Connection, _cut: str) -> None:
    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch:
            async with scripted_inference(root, patch, ()) as inference:
                async with open_lane_host(root) as host:
                    personal_id = await permitted_personal_context(host)
                    inference.enqueue_response(
                        execute_python_turn(
                            "Handing it off.",
                            f"await workspace.open({_GOAL!r})\nreturn",
                        )
                    )
                    inference.enqueue_response(_WAIT_AND_START_THE_SHELL)
                    await converse(host, personal_id, _GOAL)
                    (workspace_id,) = _children(host, personal_id)
                    parked = await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=workspace_id,
                        predicate=lambda state: _waiting(state)
                        and (operation := _shell_operation(state)) is not None
                        and operation.phase is OperationPhase.EXECUTING,
                        what="the workspace to park while its command runs",
                    )
                    operation = _shell_operation(parked)
                    assert operation is not None
                    proof = _Parked(
                        workspace_id=ContextId(workspace_id),
                        shell_operation_id=operation.operation_id,
                        next_step_seq=int(parked.next_step_seq()),
                    )
                    hold_host_at_cut(connection, proof.model_dump_json().encode())

    asyncio.run(run())


class _HeldClock:
    """The schedule clock and command time, moved only by the test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = OccurredAt(time())
        self._changed = anyio.Event()
        clock = self

        async def wait_until(_clock: SystemScheduleClock, _due_at: OccurredAt) -> None:
            await clock._changed.wait()

        monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
        monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _: clock.now)

    def move_to(self, instant: float) -> None:
        self.now = OccurredAt(instant)
        previous, self._changed = self._changed, anyio.Event()
        previous.set()


async def test_a_killed_host_resumes_a_workspace_shell_and_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    parked = _Parked.model_validate_json(
        await kill_host_at_cut(_park_with_a_running_shell, root, "parked")
    )
    workspace = parked.workspace_id
    clock = _HeldClock(monkeypatch)

    def parked_after(seq: int):
        return lambda current: current.next_step_seq() > seq and _parked(current)

    async with scripted_inference(
        root, monkeypatch, (_RUN_A_NEW_COMMAND, _PARK_AGAIN)
    ) as inference:
        async with open_lane_host(root) as host:
            state = host_server_state(host.app)
            # The person opens the workspace; it opens with current state.
            progress = await host.http.get(f"/ui-api/v1/contexts/{workspace}/progress")
            assert progress.status_code == 200, progress.text

            # The killed command's end wakes the workspace, which runs a new one.
            told = await wait_for_context_state(
                state,
                context_id=str(workspace),
                predicate=parked_after(parked.next_step_seq),
                what="the killed command's end to wake the workspace",
            )
            complete = await state.services.runtime.snapshot(workspace)
            killed = complete.operations.require(parked.shell_operation_id)
            assert killed.outcome is OperationOutcome.OUTCOME_UNKNOWN
            invocations = tuple(
                operation
                for operation in complete.operations.operations
                if operation.request.name == "shell.invocation"
            )
            assert [operation.outcome for operation in invocations] == [
                OperationOutcome.OUTCOME_UNKNOWN,
                OperationOutcome.SUCCEEDED,
            ]

            # The hourly wait is still registered, and its next firing wakes it.
            assert _waiting(told)
            (subscription,) = (
                record
                for record in told.events.subscriptions
                if record.subscription.origin.value == "agent"
            )
            assert subscription.fire_count == 0
            (due,) = (
                schedule.due_at
                for schedule in told.schedules.pending()
                if getattr(schedule.target, "subscription_id", None)
                == subscription.subscription.subscription_id
            )
            clock.move_to(float(due))
            fired = await wait_for_context_state(
                state,
                context_id=str(workspace),
                predicate=parked_after(told.next_step_seq()),
                what="the hourly firing to wake the workspace and park it again",
            )
            assert (
                fired.events.require(
                    subscription.subscription.subscription_id
                ).fire_count
                == 1
            )
            assert not any(item.active_wait is not None for item in fired.work.items)
            progress = await host.http.get(f"/ui-api/v1/contexts/{workspace}/progress")
            assert progress.status_code == 200, progress.text
        assert inference.request_count == 2
