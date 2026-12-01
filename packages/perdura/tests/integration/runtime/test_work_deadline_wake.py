"""A real ``wait(timeout=...)`` deadline elapses and wakes its owning Run by itself.

Here the deadline is a real near-future relative timeout, the owning Step
suspends on it, and nothing in the test resumes the Run: the only thing that
can end the suspension is the real ``ScheduleService`` reaching the deadline
and committing ``work.wait.resolved``. A scheduler that never fires hangs this
test rather than passing it.

The wake is not raced against a fixed sleep. The suspended Step holds no timer
of its own, so the resumed Step's own clock reading is bounded below by the
deadline it was suspended on, and the resumed Step's mailbox names the
canonical resolution fact that woke it -- as the one ``context.changed`` line that
states it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
from anyio.abc import TaskStatus
from helpers.context_completion import wait_for_context_completion
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    open_test_http_client,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.json_narrowing import as_dict, as_list
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.work_operations import WorkRequest
from perdura.abi.plugin.host_ports import PreparedEffectPort
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.contracts.dashboard.steps import (
    DashboardStepFullContextView,
)
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.work.messages import WORK_WAIT_RESOLVED
from perdura.primitive.identities import ContextId, LogPosition, StepId
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as PublicContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

# Far enough ahead that the deadline is unambiguously in the future when the
# schedule is armed, short enough that the suspension is the whole wait.
_DEADLINE_OFFSET_SECONDS = 2.0

# The second wait a Step declares after the first deadline fired while it was
# still running. Long enough that the Step's own clock separates "woken by the
# notice about the wait it replaced" from "woken by the wait it now holds": the
# first notice is already pending when the Step parks, so a wake it caused is
# immediate, while this deadline cannot elapse before it is armed. A Step's
# clock is its recorded start plus a microsecond per read, so the registration
# instant the Step reads is at most the real one, and the due instant it
# derives is a lower bound of the real deadline.
_SECOND_DEADLINE_OFFSET_SECONDS = 6.0

# `work.wait.resolved` itself is internal: the eleven canonical Context
# facts carry no mailbox presentation of their own (`NoTaskAudience` /
# `WakeNever`), and one `context.changed` line is the thing an Agent sees and
# wakes on. The resolution the deadline commits therefore
# reaches the owner as this name carrying a `wait_resolved` Work line.
_CONTEXT_CHANGED = str(CONTEXT_CHANGED)
_WAIT_RESOLVED_LINE = {"change": "work", "transition": "wait_resolved"}

_RELEASE_MARKER = ".perdura/step_released.marker"
_COMPUTE_UNTIL_RELEASED = f"""
from pathlib import Path

released_marker = Path(me.workspace) / {_RELEASE_MARKER!r}
spins = 0
while not released_marker.exists():
    spins += 1
"""


def _release_computing_run(workspace: Path) -> None:
    marker = workspace / _RELEASE_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("released", encoding="utf-8")


# KEEP: named_wake — wait(timeout=...) then suspend(); the next Provider turn is a new Step.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds a fixed Work relative-deadline wait and records timestamps; interpolation supplies only fixture timeout numbers, with no dependency acquisition.",
)
def _build_relative_suspend_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Suspending one WorkItem on a relative timeout.",
        f"""import time

reminder_work = await work.create(
    goal="wake after a relative timeout",
    refs=[me.mailbox[0][0]],
    done_when=["the deadline wait completed"],
)
await reminder_work.start()
reminder_registered_at = time.time()
reminder_due_at = reminder_registered_at + {_DEADLINE_OFFSET_SECONDS}
await reminder_work.wait(timeout={_DEADLINE_OFFSET_SECONDS})
reminder_wait_before_suspend = reminder_work.active_wait
await suspend()""",
    )


_RELATIVE_SUSPEND_PROGRAM = _build_relative_suspend_program()

# The wait the replacement drops. Far enough ahead that the run finishes long
# before it would have been due, so a resumed_at below it is proof that the
# schedule it armed never fired.
_REPLACED_OFFSET_SECONDS = 40.0


# KEEP: named_wake — wait then suspend(); the next Provider turn is a new Step.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds two fixed Work deadline waits and records their replacement state; interpolation supplies only fixture timeout numbers, with no dependency acquisition.",
)
def _build_replace_suspend_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Replacing one held deadline wait with a nearer one.",
        f"""import time

replaced_work = await work.create(
    goal="replace the wait this item holds",
    refs=[me.mailbox[0][0]],
    done_when=["the deadline wait completed"],
)
await replaced_work.start()
replaced_registered_at = time.time()
first_state = await replaced_work.wait(timeout={_REPLACED_OFFSET_SECONDS})
replaced_first_deadline = replaced_work.active_wait["wait"]["due_at"]
second_state = await replaced_work.wait(timeout={_DEADLINE_OFFSET_SECONDS})
replaced_held_wait = replaced_work.active_wait
await suspend()""",
    )


_REPLACE_SUSPEND_PROGRAM = _build_replace_suspend_program()

_REPLACE_RESUME_PROGRAM = execute_python_turn(
    "Withdrawing on the WorkItem the replacing deadline woke.",
    """import time

replaced_resumed_at = time.time()
withdrawn_state = await replaced_work.withdraw()
replaced_wait_after_resume = withdrawn_state.get("wait")
await replaced_work.complete()
replaced_phase = replaced_work.phase
report = {
    "registered_at": replaced_registered_at,
    "resumed_at": replaced_resumed_at,
    "first_deadline_at": replaced_first_deadline,
    "held_wait_deadline_at": replaced_held_wait["wait"]["due_at"],
    "wait_after_resume": replaced_wait_after_resume,
    "withdrawn_names_a_wait": "wait" in withdrawn_state,
    "withdrawn_phase": withdrawn_state["phase"],
    "phase": replaced_phase,
}
"""
    + written_report_return(),
)

_DEADLINE_RESUME_PROGRAM = execute_python_turn(
    "Completing the WorkItem the deadline woke.",
    """import time

reminder_resumed_at = time.time()
resumed_state = await reminder_work.withdraw()
reminder_wait_after_resume = resumed_state.get("wait")
completed = await reminder_work.complete()
reminder_phase = completed["phase"]
report = {
    "registered_at": reminder_registered_at,
    "due_at": reminder_due_at,
    "resumed_at": reminder_resumed_at,
    "wait_kind_before_suspend": reminder_wait_before_suspend["wait"]["kind"],
    "wait_after_resume": reminder_wait_after_resume,
    "phase": reminder_phase,
}
"""
    + written_report_return(),
)


# The first deadline fires while this Step is still running, and the Step then
# declares the wait it actually intends to be woken on. A Step does not wait,
# so it computes until the test releases it, and the test releases it only once
# the first deadline's resolution is committed: that is what makes the race the
# scenario is about reachable on purpose. The second `wait()` is admitted only
# once the fired deadline has cleared the first registration, and the notice
# about that first wait is left unread in the inbox.
# KEEP: named_wake — wait then suspend(); the next Provider turn is a new Step.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed Work wait replacement and the fixture-owned release-marker computation loop; interpolations are timeout numbers and that fixed file-observation fragment.",
)
def _build_replaced_wait_suspend_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Replacing an elapsed deadline with the next one.",
        f"""import time

replaced_work = await work.create(
    goal="replace one elapsed deadline with the next",
    refs=[me.mailbox[0][0]],
    done_when=["the deadline wait completed"],
)
await replaced_work.start()
await replaced_work.wait(timeout={_DEADLINE_OFFSET_SECONDS})
{_COMPUTE_UNTIL_RELEASED}
first_wait_cleared = True
second_registered_at = time.time()
second_due_at = second_registered_at + {_SECOND_DEADLINE_OFFSET_SECONDS}
await replaced_work.wait(timeout={_SECOND_DEADLINE_OFFSET_SECONDS})
await suspend()""",
    )


_REPLACED_WAIT_SUSPEND_PROGRAM = _build_replaced_wait_suspend_program()

_REPLACED_WAIT_RESUME_PROGRAM = execute_python_turn(
    "Reading the clock the moment this Run is woken.",
    """import time

resumed_at = time.time()
resumed_state = await replaced_work.withdraw()
wait_after_resume = resumed_state.get("wait")
completed = await replaced_work.complete()
phase = completed["phase"]
report = {
    "first_wait_cleared": first_wait_cleared,
    "second_registered_at": second_registered_at,
    "second_due_at": second_due_at,
    "resumed_at": resumed_at,
    "wait_after_resume": wait_after_resume,
    "phase": phase,
}
"""
    + written_report_return(),
)


# The same elapsed-while-running deadline, with nothing declared after it: the
# unread notice is the only thing that can end this suspension. The Step
# computes until the test releases it once the deadline's resolution is
# committed, exactly as above.
# KEEP: named_wake — wait then suspend(); the next Provider turn is a new Step.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds a fixed Work wait and fixture release-marker computation loop before suspension; interpolations are a timeout and that fixed file-observation fragment.",
)
def _build_elapsed_mid_step_suspend_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Suspending on a deadline that already fired.",
        f"""import time

noticed_work = await work.create(
    goal="suspend after this deadline already fired",
    refs=[me.mailbox[0][0]],
    done_when=["the deadline wait completed"],
)
await noticed_work.start()
await noticed_work.wait(timeout={_DEADLINE_OFFSET_SECONDS})
{_COMPUTE_UNTIL_RELEASED}
wait_cleared = True
suspended_at = time.time()
await suspend()""",
    )


_ELAPSED_MID_STEP_SUSPEND_PROGRAM = _build_elapsed_mid_step_suspend_program()

_ELAPSED_MID_STEP_RESUME_PROGRAM = execute_python_turn(
    "Completing the WorkItem the unread notice woke.",
    """import time

resumed_at = time.time()
resumed_state = await noticed_work.withdraw()
wait_after_resume = resumed_state.get("wait")
completed = await noticed_work.complete()
phase = completed["phase"]
report = {
    "wait_cleared": wait_cleared,
    "suspended_at": suspended_at,
    "resumed_at": resumed_at,
    "wait_after_resume": wait_after_resume,
    "phase": phase,
}
"""
    + written_report_return(),
)


def _wait_resolved_lines(
    context: DashboardStepFullContextView,
) -> tuple[dict[str, object], ...]:
    """Every `wait_resolved` Work line in one Step's own recorded mailbox."""

    assert context.mailbox_items is not None
    return tuple(
        narrowed_line
        for item in context.mailbox_items
        if str(item.message.meta.name) == _CONTEXT_CHANGED
        for line in as_list(
            item.message.data.get("lines"),
            description="context.changed lines",
        )
        for narrowed_line in [as_dict(line, description="one context.changed line")]
        if _WAIT_RESOLVED_LINE.items() <= narrowed_line.items()
    )


def _context_request(task: str) -> ContextCreateRequest:
    return ContextCreateRequest(
        goal=task,
        spec=ContextCreateSpec(
            model_id="fake-model",
            mcp_servers=(),
        ),
    )


async def _written_report(
    store_root: Path, run: ContextCompletionReport
) -> dict[str, object]:
    return dict(
        await read_written_json_object(
            store_root,
            ContextId(run.context_id),
            context="deadline wake report",
        )
    )


async def _run(client: Client, task: str) -> ContextCompletionReport:
    result = await client.contexts.create(
        _context_request(task),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    completed = await wait_for_context_completion(
        client, PublicContextId(result.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    return completed.unwrap()


@asynccontextmanager
async def _run_releasing_once_the_first_deadline_resolved(
    store_root: Path, task: str
) -> AsyncIterator[ContextCompletionReport]:
    """Run once, holding its Step until the first deadline has fired.

    The Step spins until its test release marker appears after registering its first
    wait; this releases it only once that wait's resolution is committed, so
    the deadline fires while the Step is still running by construction rather
    than by how long a loop happens to take.
    """

    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        state = host_server_state(app)
        async with Client.connect(
            "http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            token=http_app_token(app),
        ) as client:
            started_result = await client.contexts.create(
                _context_request(task),
                idempotency_key=IdempotencyKey(f"start:{task}"),
            )
            assert isinstance(started_result, Success), started_result
            started = started_result.unwrap()
            context_id = ContextId(started.context_id)
            runtime = state.services.runtime
            subscription = runtime.subscribe(context_id)
            position = LogPosition(0)
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while True:
                        page = await runtime.read_after(context_id, position, limit=256)
                        if any(
                            message.meta.name == WORK_WAIT_RESOLVED
                            for _position, _schema_version, message in page
                        ):
                            break
                        if page:
                            position = page[-1][0]
                        await subscription.receive()
            finally:
                await subscription.aclose()
            _release_computing_run(context_workspace_root(store_root, context_id))
            result = await wait_for_context_completion(
                client, PublicContextId(started.context_id)
            )

        assert isinstance(result, Success), result
        yield result.unwrap()


@pytest.fixture(params=[False, True], ids=["uncontended", "contended-admission"])
async def work_admission_contention(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    if not request.param:
        yield
        return
    original_prepare = RunOwnedOperationExecutor.prepare_work
    contended = False

    async def hold_admission(
        coordinator: ContextAdmissionCoordinator,
        *,
        task_status: TaskStatus[None],
    ) -> None:
        async with coordinator.hold():
            task_status.started()
            # Inject a runtime admission delay longer than the provider's
            # declared ceiling. The Work operation has not started yet.
            await anyio.sleep(float(SyscallCeiling.INLINE.seconds) + 0.25)

    async def contended_prepare(
        executor: RunOwnedOperationExecutor,
        operation: WorkOperation,
        request: WorkRequest,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        nonlocal contended
        if operation is not WorkOperation.CREATE or contended:
            return await original_prepare(executor, operation, request, ctx)
        contended = True
        # The contender holds admission first, so the Work operation queues
        # behind it. Its task group opens and closes in this one task.
        async with anyio.create_task_group() as contenders:
            await contenders.start(hold_admission, executor.coordinator)
            return await original_prepare(executor, operation, request, ctx)

    # Work enters through prepare_work. run() reads canonical code and
    # never sees a Work operation, so patching it would not contend.
    monkeypatch.setattr(RunOwnedOperationExecutor, "prepare_work", contended_prepare)
    yield


@pytest.mark.anyio
async def test_an_elapsing_relative_timeout_resumes_its_owner_without_a_manual_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    work_admission_contention: None,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_RELATIVE_SUSPEND_PROGRAM, _DEADLINE_RESUME_PROGRAM),
    ) as inference:
        async with open_test_http_client(store_root) as client:
            run = await _run(client, "wake one work item on a relative timeout")

            assert run.execution_status is ContextExecutionStatus.IDLE, (
                run.execution_error
            )
            # Exactly two turns: the suspending Step and the Step the deadline
            # woke. Nothing else ran.
            assert inference.request_count == 2

            report = await _written_report(store_root, run)
            # A relative timeout registers a deadline wait.
            assert report["wait_kind_before_suspend"] == "deadline"
            # The resolved deadline leaves no standing obligation on the WorkItem.
            assert report["wait_after_resume"] is None
            assert report["phase"] == "completed"

            registered_at = report["registered_at"]
            due_at = report["due_at"]
            resumed_at = report["resumed_at"]
            assert isinstance(registered_at, float)
            assert isinstance(due_at, float)
            assert isinstance(resumed_at, float)
            assert due_at == registered_at + _DEADLINE_OFFSET_SECONDS
            # The Run stayed suspended across the whole declared interval: the deadline
            # elapsed rather than resolving at registration. Registration happens
            # after the Step's clock reading, so this bound is a lower one.
            assert resumed_at >= due_at, (report, _DEADLINE_OFFSET_SECONDS)

            steps = await read_test_context_steps(store_root, ContextId(run.context_id))
            # The suspending Step and the resumed one.
            assert len(steps) == 2, steps
            # No manual repair path ran: the resolution came from the schedule alone.
            invoked = {tool.name for step in steps for tool in step.tool_calls}
            assert "work.item.wait" in invoked, invoked

            # The mailbox that carries the resolution belongs to the Step the deadline woke.
            resumed_step = steps[-1]
            resumed_context = await read_test_context_step_context(
                store_root,
                ContextId(run.context_id),
                StepId(resumed_step.step_id),
            )
            assert resumed_context.mailbox_items is not None
            resumed_message_names = tuple(
                str(item.message.meta.name) for item in resumed_context.mailbox_items
            )
            resolution_lines = _wait_resolved_lines(resumed_context)
            assert resolution_lines, (
                "the owning Run must resume on the deadline's canonical resolution "
                f"fact rather than on its own suspend; mailbox={resumed_message_names!r}"
            )
            assert [line["goal"] for line in resolution_lines] == [
                "wake after a relative timeout"
            ]


@pytest.mark.anyio
async def test_a_notice_about_a_replaced_wait_does_not_wake_its_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WAIT-STALE-003, through the production stack.

    The deadline of the first wait fires while the Step that registered it is
    still running, so its `context.changed` notice is committed and left unread.
    The same Step then declares a second wait and parks. The Run holds that
    second wait, so the only wake it is owed is the second wait's own outcome:
    the resumed Step's clock is bounded below by the second deadline, exactly
    as the first scenario's is bounded below by the only deadline it declares.
    """

    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_REPLACED_WAIT_SUSPEND_PROGRAM, _REPLACED_WAIT_RESUME_PROGRAM),
    ) as inference:
        async with _run_releasing_once_the_first_deadline_resolved(
            store_root, "replace one elapsed deadline with the next"
        ) as run:
            assert run.execution_status is ContextExecutionStatus.IDLE, (
                run.execution_error
            )
            assert inference.request_count == 2

            report = await _written_report(store_root, run)
            # The scenario is only itself when the first deadline really fired inside
            # the Step: that is what makes the second registration admissible and the
            # first notice unread.
            assert report["first_wait_cleared"] is True, report
            # The second wait resolved on its own deadline, leaving no obligation.
            assert report["wait_after_resume"] is None
            assert report["phase"] == "completed"

            second_registered_at = report["second_registered_at"]
            second_due_at = report["second_due_at"]
            resumed_at = report["resumed_at"]
            assert isinstance(second_registered_at, float)
            assert isinstance(second_due_at, float)
            assert isinstance(resumed_at, float)
            assert (
                second_due_at == second_registered_at + _SECOND_DEADLINE_OFFSET_SECONDS
            )
            # The unread notice about the replaced wait was already pending when the
            # Step parked, so a wake it caused would land here, far below this bound.
            assert resumed_at >= second_due_at, (
                report,
                _SECOND_DEADLINE_OFFSET_SECONDS,
            )

            steps = await read_test_context_steps(store_root, ContextId(run.context_id))
            assert len(steps) == 2, steps
            resumed_step = steps[-1]
            resumed_context = await read_test_context_step_context(
                store_root,
                ContextId(run.context_id),
                StepId(resumed_step.step_id),
            )
            # Both notices reach the woken Step: the WorkItem holds no wait once the
            # second one resolved, so neither line is about a wait this Run has moved
            # past any more. What the Step is woken *by* is the second deadline, which
            # is what the clock above states.
            assert [line["goal"] for line in _wait_resolved_lines(resumed_context)] == [
                "replace one elapsed deadline with the next",
                "replace one elapsed deadline with the next",
            ]


@pytest.mark.anyio
async def test_a_deadline_that_fires_mid_step_still_wakes_the_step_that_parks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WAIT-STALE-004: the same race, with nothing declared after the deadline.

    The notice is the Run's only waker here, so its delivery is the whole
    scenario: a rule that dropped it would leave this Run parked for ever
    rather than fail an assertion.
    """

    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_ELAPSED_MID_STEP_SUSPEND_PROGRAM, _ELAPSED_MID_STEP_RESUME_PROGRAM),
    ) as inference:
        async with _run_releasing_once_the_first_deadline_resolved(
            store_root, "suspend after a deadline already fired"
        ) as run:
            assert run.execution_status is ContextExecutionStatus.IDLE, (
                run.execution_error
            )
            assert inference.request_count == 2

            report = await _written_report(store_root, run)
            assert report["wait_cleared"] is True, report
            assert report["wait_after_resume"] is None
            assert report["phase"] == "completed"
            suspended_at = report["suspended_at"]
            resumed_at = report["resumed_at"]
            assert isinstance(suspended_at, float)
            assert isinstance(resumed_at, float)
            assert resumed_at >= suspended_at, report

            steps = await read_test_context_steps(store_root, ContextId(run.context_id))
            assert len(steps) == 2, steps
            resumed_step = steps[-1]
            resumed_context = await read_test_context_step_context(
                store_root,
                ContextId(run.context_id),
                StepId(resumed_step.step_id),
            )
            assert [line["goal"] for line in _wait_resolved_lines(resumed_context)] == [
                "suspend after this deadline already fired"
            ]
            assert [
                line["wake_reason"] for line in _wait_resolved_lines(resumed_context)
            ] == ["timeout"]


@pytest.mark.anyio
async def test_a_new_wait_replaces_the_held_one_and_the_replaced_deadline_never_fires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WAIT-REPLACE-001/002/003/004 through the production stack.

    The second `wait()` is not refused: the WorkItem holds the wait registered
    last, the call names the one it dropped in the form the state's own `wait`
    field uses, and the run is woken by the replacing deadline rather than by
    the one it replaced. A `withdraw()` on the item the wake left holding
    nothing returns that state instead of raising.
    """

    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_REPLACE_SUSPEND_PROGRAM, _REPLACE_RESUME_PROGRAM),
    ) as inference:
        async with open_test_http_client(store_root) as client:
            run = await _run(client, "replace one work item's held wait")

            assert run.execution_status is ContextExecutionStatus.IDLE, (
                run.execution_error
            )
            assert inference.request_count == 2

            report = await _written_report(store_root, run)
            # The nearer deadline replaced the held wait, independently of
            # the state renderer's keys or description of the withdrawn wait.
            first_deadline = report["first_deadline_at"]
            held_deadline = report["held_wait_deadline_at"]
            assert isinstance(first_deadline, (int, float))
            assert isinstance(held_deadline, (int, float))
            assert held_deadline < first_deadline

            registered_at = report["registered_at"]
            resumed_at = report["resumed_at"]
            held_deadline_at = report["held_wait_deadline_at"]
            assert isinstance(registered_at, float)
            assert isinstance(resumed_at, float)
            assert isinstance(held_deadline_at, float)
            # The deadline the item held is the replacement's, and the replaced one --
            # cancelled with the wait it belonged to -- never resolves a wait.
            assert held_deadline_at < registered_at + _REPLACED_OFFSET_SECONDS
            assert resumed_at >= registered_at + _DEADLINE_OFFSET_SECONDS

            # The replacing deadline resolved the one wait the item held, so the
            # withdrawal that follows it asks for a state that already holds: it
            # returns that state, naming no wait, and leaves the item active.
            assert report["wait_after_resume"] is None
            assert report["withdrawn_names_a_wait"] is False
            assert report["withdrawn_phase"] == "active"
            assert report["phase"] == "completed"

            steps = await read_test_context_steps(store_root, ContextId(run.context_id))
            assert len(steps) == 2, steps
            invoked = {tool.name for step in steps for tool in step.tool_calls}
            assert "work.item.wait" in invoked, invoked
            assert "work.item.withdraw" in invoked, invoked

            resumed_step = steps[-1]
            resumed_context = await read_test_context_step_context(
                store_root,
                ContextId(run.context_id),
                StepId(resumed_step.step_id),
            )
            assert resumed_context.mailbox_items is not None
            resumed_message_names = tuple(
                str(item.message.meta.name) for item in resumed_context.mailbox_items
            )
            resolution_lines = [
                narrowed_line
                for item in resumed_context.mailbox_items
                if str(item.message.meta.name) == _CONTEXT_CHANGED
                for line in as_list(
                    item.message.data.get("lines"),
                    description="context.changed lines",
                )
                for narrowed_line in [
                    as_dict(line, description="one context.changed line")
                ]
                if _WAIT_RESOLVED_LINE.items() <= narrowed_line.items()
            ]
            # Exactly one wait resolved for this item: the replacing one. The replaced
            # registration resolved nothing, before or after its original deadline.
            assert [line["goal"] for line in resolution_lines] == [
                "replace the wait this item holds"
            ], resumed_message_names


pytestmark = pytest.mark.contract_family("runtime.work")
