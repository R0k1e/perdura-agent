"""A `suspend()` parks when something will wake the Run, and is refused otherwise.

Each case is one real Agent run against a scripted provider: a real Shell command the
test releases, a real timer subscription, and the Steps the runtime recorded. A
park held only by a Handle that is not ready needs no WorkItem and no
registered wait, an ACTIVE WorkItem does not refuse a park something will
wake, and an ACTIVE WorkItem with nothing to wake its Run still does.

One Host serves the four Runs, one after another; each test reads its own Run.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    json_object,
    observed_once,
    read_written_json_object,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.work.models import WorkPhase
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.run.boundary_refusal import RunBoundaryKind, RunBoundaryNextAction
from perdura.kernel.run.inbox_lane import next_step_wake_message_ids, pending_lane_from
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId, RunId
from perdura.sdk import (
    Client,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as PublicContextId
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("a-park-needs-a-waker-or-finished-work"),
]

_OBSERVATION_KEY = "a-park-needs-a-waker-or-finished-work"

_COMMAND_MAY_FINISH_MARKER = "command_may_finish.marker"

_SPAWN_A_COMMAND_THE_TEST_RELEASES = f"""from pathlib import Path

release_marker = str(Path(me.agentdir) / {_COMMAND_MAY_FINISH_MARKER!r})
session = await shell.new_session()
pending = await session.spawn(
    [
        "bash",
        "-c",
        'while [ ! -e "$1" ]; do sleep 0.1; done; printf released',
        "release-wait",
        release_marker,
    ],
    timeout=None)
"""

_START_WORK_IN_PROGRESS = """held_work = await work.create(
    goal="hold work in progress across the park",
    refs=[me.mailbox[0][0]],
    done_when=["the park was observed"])
await held_work.start()
"""

# KEEP: named_wake -- spawn then suspend(); the next Provider turn is a new Step.
_PARK_ON_A_PENDING_HANDLE = execute_python_turn(
    "Starting a command and parking until it is ready.",
    _SPAWN_A_COMMAND_THE_TEST_RELEASES + "await suspend()",
)

_READ_THE_RESULT = execute_python_turn(
    "Reading the result the readiness delivered.",
    """pending_result = await pending.get()
report = {"stdout": pending_result["stdout"]}
"""
    + written_report_return(),
)

# KEEP: named_wake -- work in progress, a pending Handle, then suspend().
_PARK_WORK_IN_PROGRESS_ON_A_PENDING_HANDLE = execute_python_turn(
    "Starting work and a command, and parking until the command is ready.",
    _SPAWN_A_COMMAND_THE_TEST_RELEASES + _START_WORK_IN_PROGRESS + "await suspend()",
)

_READ_THE_RESULT_AND_CLOSE_THE_WORK = execute_python_turn(
    "Reading the result and completing the work.",
    """pending_result = await pending.get()
await held_work.complete()
report = {"stdout": pending_result["stdout"]}
"""
    + written_report_return(),
)

# KEEP: named_wake -- work in progress, a msg timer, then suspend().
_PARK_WORK_IN_PROGRESS_ON_A_TIMER = execute_python_turn(
    "Starting work and a timer, and parking until the timer fires.",
    _START_WORK_IN_PROGRESS
    + """subscription = await events.subscribe(
    source=events.source.timer.after(2.0),
    action=events.action.msg(text="the timer fired"))
await suspend()""",
)

# The refused Step: work in progress and nothing declared that could wake it.
_PARK_WORK_IN_PROGRESS_ON_NOTHING = execute_python_turn(
    "Starting work and parking with nothing to wake this Run.",
    _START_WORK_IN_PROGRESS + "await suspend()",
)

_CLOSE_THE_WORK = execute_python_turn(
    "Completing the work.",
    """closed = await held_work.complete()
report = {"work_phase": closed["phase"]}
"""
    + written_report_return(),
)

# Each Run's turns, in the order the shared Host runs them.
_PENDING_HANDLE = "park-on-a-pending-handle"
_WORK_ON_A_PENDING_HANDLE = "park-work-in-progress-on-a-pending-handle"
_WORK_ON_A_TIMER = "park-work-in-progress-on-a-timer"
_WORK_ON_NOTHING = "park-work-in-progress-on-nothing"
_TURNS = (
    _PARK_ON_A_PENDING_HANDLE,
    _READ_THE_RESULT,
    _PARK_WORK_IN_PROGRESS_ON_A_PENDING_HANDLE,
    _READ_THE_RESULT_AND_CLOSE_THE_WORK,
    _PARK_WORK_IN_PROGRESS_ON_A_TIMER,
    _CLOSE_THE_WORK,
    _PARK_WORK_IN_PROGRESS_ON_NOTHING,
    _CLOSE_THE_WORK,
)


@dataclass(frozen=True)
class _Host:
    store_root: Path
    state: HostServerState
    client: Client
    inference: QueuedInferenceServer


@dataclass(frozen=True)
class _Run:
    host: _Host
    started: ContextCreated

    @property
    def store_root(self) -> Path:
        return self.host.store_root

    @property
    def state(self) -> HostServerState:
        return self.host.state

    @property
    def context_id(self) -> ContextId:
        return ContextId(self.started.context_id)

    @property
    def run_id(self) -> RunId:
        snapshot = self.state.services.runtime.resident_state(self.context_id)
        return snapshot.runs[0].invocation.run_id

    def steps(self) -> tuple[StepProjection, ...]:
        snapshot = self.state.services.runtime.resident_state(self.context_id)
        return snapshot.steps

    def reports_given_to(self, step: StepProjection) -> tuple[StepReport, ...]:
        """The Step reports that were this Step's own input."""

        inbox = self.state.services.runtime.resident_state(self.context_id).inbox
        return tuple(
            StepReport.model_validate(frame.payload)
            for frame in map(inbox.frame, step.inbox_message_ids)
            if frame.meta.name == STEP_REPORT
        )

    async def parks_without_taking_a_step(self) -> None:
        await wait_for_run_phase(
            self.state,
            context_id=self.started.context_id,
            run_id=self.run_id,
            phase=RunPhase.WAITING,
        )
        snapshot = self.state.services.runtime.resident_state(self.context_id)
        assert snapshot.run(self.run_id).wait_reason is not None
        lane = pending_lane_from(
            self.state.services.runtime.contexts.artifacts_for(
                self.context_id
            ).message_definitions
        )
        assert (
            next_step_wake_message_ids(
                snapshot,
                snapshot.run(self.run_id),
                lane,
                self.state.services.runtime.contexts.artifacts_for(
                    self.context_id
                ).message_definitions,
            )
            == ()
        )

    def release_the_command(self) -> None:
        release = (
            context_shared_root(self.store_root, self.context_id)
            / _COMMAND_MAY_FINISH_MARKER
        )
        release.parent.mkdir(parents=True, exist_ok=True)
        release.write_text("released", encoding="utf-8")

    async def succeeds(self) -> None:
        result = await wait_for_context_completion(
            self.host.client, PublicContextId(self.context_id)
        )
        assert isinstance(result, Success), result
        context = result.unwrap()
        assert context.execution_status is ContextExecutionStatus.IDLE, (
            context.execution_error
        )


async def _start(host: _Host, name: str) -> _Run:
    started_result = await host.client.contexts.create(
        ContextCreateRequest(
            goal=name,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=[],
                sandbox=SandboxMode.FULL_ACCESS,
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{name}"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    await wait_for_context_state(
        host.state,
        context_id=started.context_id,
        predicate=lambda snapshot: bool(snapshot.runs),
        what="the Context's initial execution to be admitted",
    )
    return _Run(host=host, started=started)


async def _mailbox_of_step(run: _Run, step_index: int) -> dict[str, object]:
    """What one Step was given, by Message name."""

    steps = await read_test_context_steps(run.store_root, run.context_id)
    step_id = next(step.step_id for step in steps if int(step.step_seq) == step_index)
    context = await read_test_context_step_context(
        run.store_root, run.context_id, step_id
    )
    assert context.mailbox_items is not None
    return {
        str(item.message.meta.name): item.message.data for item in context.mailbox_items
    }


def _terminal_kinds(steps: tuple[StepProjection, ...]) -> list[str]:
    return [step.terminal.kind.value for step in steps if step.terminal is not None]


async def _woken_by_a_released_command(host: _Host, name: str) -> JsonObject:
    run = await _start(host, name)
    await run.parks_without_taking_a_step()
    run.release_the_command()
    await run.succeeds()
    woken_mailbox = await _mailbox_of_step(run, 1)
    report = await read_written_json_object(
        run.store_root, run.context_id, context="pending command stdout"
    )
    readiness = woken_mailbox["handle.ready"]
    assert isinstance(readiness, dict), woken_mailbox
    return json_object(
        {
            "terminal_kinds": _terminal_kinds(run.steps()),
            "readiness_result": readiness["result"],
            "report_stdout": report["stdout"],
        },
        context="released command report",
    )


async def _woken_by_a_timer(host: _Host) -> JsonObject:
    run = await _start(host, _WORK_ON_A_TIMER)
    await run.succeeds()
    woken_mailbox = await _mailbox_of_step(run, 1)
    return json_object(
        {
            "terminal_kinds": _terminal_kinds(run.steps()),
            "woken_mailbox_names": sorted(woken_mailbox),
        },
        context="timer wake report",
    )


async def _refused_with_nothing_to_wake_it(host: _Host) -> JsonObject:
    run = await _start(host, _WORK_ON_NOTHING)
    await run.succeeds()
    refused, corrective = run.steps()
    reports = run.reports_given_to(corrective)
    assert refused.terminal is not None
    assert refused.terminal.error is not None
    refusal = refused.terminal.error.boundary_refusal
    assert refusal is not None
    return {
        "refused_kind": refused.terminal.kind.value,
        "refused_error": refused.terminal.error.model_dump(mode="json"),
        "boundary": refusal.boundary.value,
        "held_by": [
            {"phase": held.phase.value, "next_action": held.next_action.value}
            for held in refusal.held_by
        ],
        "corrective_kind": (
            None if corrective.terminal is None else corrective.terminal.kind.value
        ),
        "reports_given_to_the_corrective_step": [
            {
                "outcome": report.outcome.value,
                "error": None
                if report.error is None
                else report.error.model_dump(mode="json"),
            }
            for report in reports
        ],
    }


async def _four_parks(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(store_root, monkeypatch, _TURNS) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                host = _Host(
                    store_root=store_root,
                    state=host_server_state(app),
                    client=client,
                    inference=inference,
                )
                return {
                    _PENDING_HANDLE: await _woken_by_a_released_command(
                        host, _PENDING_HANDLE
                    ),
                    _WORK_ON_A_PENDING_HANDLE: await _woken_by_a_released_command(
                        host, _WORK_ON_A_PENDING_HANDLE
                    ),
                    _WORK_ON_A_TIMER: await _woken_by_a_timer(host),
                    _WORK_ON_NOTHING: await _refused_with_nothing_to_wake_it(host),
                }


async def _run(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _four_parks(attempt_root, monkeypatch),
    )
    run = observation[name]
    assert isinstance(run, dict), name
    return run


_TWO_COMPLETED_STEPS = [
    StepTerminalKind.COMPLETED.value,
    StepTerminalKind.COMPLETED.value,
]


def _assert_woken_by_the_released_command(run: JsonObject) -> None:
    assert run["terminal_kinds"] == _TWO_COMPLETED_STEPS
    assert run["readiness_result"] == {
        "exit_code": 0,
        "stderr": "",
        "stdout": "released",
    }
    assert run["report_stdout"] == "released"


@pytest.mark.anyio
async def test_a_task_with_no_workitem_parks_on_a_pending_handle_and_is_woken(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_woken_by_the_released_command(
        await _run(module_temp_root, monkeypatch, _PENDING_HANDLE)
    )


@pytest.mark.anyio
async def test_work_in_progress_parks_on_a_pending_handle_and_is_woken(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_woken_by_the_released_command(
        await _run(module_temp_root, monkeypatch, _WORK_ON_A_PENDING_HANDLE)
    )


@pytest.mark.anyio
async def test_work_in_progress_parks_on_an_active_msg_timer_and_is_woken(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await _run(module_temp_root, monkeypatch, _WORK_ON_A_TIMER)

    assert run["terminal_kinds"] == _TWO_COMPLETED_STEPS
    names = run["woken_mailbox_names"]
    assert isinstance(names, list)
    assert "event.fired" in names


@pytest.mark.anyio
async def test_work_in_progress_with_nothing_to_wake_it_is_refused_and_continues(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await _run(module_temp_root, monkeypatch, _WORK_ON_NOTHING)

    assert run["refused_kind"] == StepTerminalKind.FAILED.value
    assert run["boundary"] == RunBoundaryKind.WAIT.value
    assert run["held_by"] == [
        {
            "phase": WorkPhase.ACTIVE.value,
            "next_action": RunBoundaryNextAction.ACTIVE_WITH_NO_WAKER.value,
        }
    ]
    assert run["corrective_kind"] == StepTerminalKind.COMPLETED.value
    # The Run was continued by the refusal itself: the corrective Step was
    # given the refused Step's report, which carries the refusal.
    assert run["reports_given_to_the_corrective_step"] == [
        {"outcome": StepReportOutcome.FAILED.value, "error": run["refused_error"]}
    ]
