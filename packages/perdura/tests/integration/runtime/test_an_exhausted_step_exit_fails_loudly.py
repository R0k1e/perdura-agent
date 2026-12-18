"""A refused Step exit fails its Run; recovery admits an ordinary new Run.

One Host under one kernel-recovery overlay serves both scenarios. Its Context
Run loop first refuses every completed Step exit, which fails a root Run; then
only a delegated child's, which a parent observes; then none, and a fresh Run
succeeds.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import httpx
import pytest
import yaml
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM, OBSERVED_REF
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_steps,
)
from helpers.queued_inference import (
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.api.http.deps import HostServerState
from perdura.infra.config.paths import instance_config_path
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.definitions import RECORD_STEP_EXIT as RUN_RECORD_STEP_EXIT
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.primitive.identities import RunId as RuntimeRunId
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalErrorCode,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("an-exhausted-step-exit-fails-loudly"),
]

_OBSERVATION_KEY = "an-exhausted-step-exit-fails-loudly"

# Dispatch offers an exit once and retries it this many times.
_KERNEL_RECOVERY_ATTEMPTS = 2
_EXIT_OFFERS = _KERNEL_RECOVERY_ATTEMPTS + 1

_REFUSAL_MARKER = "exit-refused-by-the-scenario-7c41"

# KEEP: the refused Run and child Run consume this turn.
_CONTINUING_STEP = execute_python_turn(
    "Recording progress before the Run refuses to settle.",
    '''progress_marker = "this Step's exit is refused"''',
)

# KEEP: the fresh Run consumes this following scripted turn.
_RETURNING_STEP = execute_python_turn(
    "Returning once the attempt was replaced.",
    """return {"restarted": True}""",
)

_PARENT_DELEGATES = execute_python_turn(
    "Delegating to a child Run and waiting for it.",
    f"""child_work = await work.create(
    "Receive the child Context goal result.",
    refs=[{OBSERVED_REF}],
    done_when=["the child goal completed"],
)
await child_work.start()
child = await agents.create("Record one piece of progress and return.", returns=dict[str, bool])
await suspend()""",
)

_PARENT_SEES_THE_FAILURE = execute_python_turn(
    "Reading the child's failed goal and sending it independent input.",
    """try:
    await child.result()
except OperationFailed as failed:
    child_failure = failed.error.code
else:
    raise RuntimeError("The failed child had a result")
await child.send("Finish the goal after the failed execution.")
await events.subscribe(source=events.source.timer.after(3600.0), action=events.action.msg("Continue."))
await suspend()""",
)

_CHILD_RETURNS = execute_python_turn(
    "Completing the child's pending goal under fresh execution authority.",
    'return {"child_recovered": True}',
)

_PARENT_READS_THE_CHILD = execute_python_turn(
    "Reading the child's completed goal after its earlier execution failed.",
    """child_value = await child.result()
await child_work.complete()
report = {"child_value": child_value, "child_failure": child_failure}
"""
    + written_report_return(),
)

# The refused root Run, the parent and its child, then the fresh Run.
_TURNS = (
    _CONTINUING_STEP,
    OBSERVE_INPUT_PROGRAM,
    _PARENT_DELEGATES,
    _CONTINUING_STEP,
    _PARENT_SEES_THE_FAILURE,
    _CHILD_RETURNS,
    _PARENT_READS_THE_CHILD,
    _RETURNING_STEP,
)


class _InjectedExitRefusal(RuntimeError):
    """What the Context Run loop raises for a refused Step exit in this file."""


class _Refusing(Enum):
    EVERY_COMPLETED_EXIT = "every completed exit"
    A_CHILD_COMPLETED_EXIT = "a delegated child's completed exit"
    NOTHING = "nothing"


class _RefusedStepExit:
    """Track injected refusals while a Run Step exit is retried."""

    def __init__(self) -> None:
        self.refusing = _Refusing.EVERY_COMPLETED_EXIT
        self.offers: dict[_Refusing, int] = dict.fromkeys(_Refusing, 0)
        self.child_context_id: RuntimeContextId | None = None
        self.exit_attempts: list[tuple[str, str, StepTerminalKind, str | None]] = []


def _write_runtime_overlay(store_root: Path) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "step_execution": {
                        "max_kernel_recovery_attempts": _KERNEL_RECOVERY_ATTEMPTS,
                    }
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )


@dataclass(frozen=True)
class _OpenHost:
    client: Client
    state: HostServerState


@asynccontextmanager
async def _open_host(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: Sequence[ScriptedTurn],
) -> AsyncIterator[_OpenHost]:
    async with scripted_inference(store_root, monkeypatch, responses):
        _write_runtime_overlay(store_root)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                yield _OpenHost(client=client, state=host_server_state(app))


async def _create_context(host: _OpenHost, task: str) -> tuple[str, str, str]:
    started = await host.client.contexts.create(
        ContextCreateRequest(
            goal=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(started, Success), started
    receipt = started.unwrap()
    snapshot = await wait_for_context_state(
        host.state,
        context_id=receipt.context_id,
        predicate=lambda current: bool(current.runs),
        what="the initial execution admission",
    )
    return (
        receipt.context_id,
        receipt.channel_id,
        str(snapshot.runs[0].invocation.run_id),
    )


async def _await_run_phase(
    host: _OpenHost,
    context_id: str,
    run_id: str,
    phase: RunPhase,
) -> None:
    try:
        await wait_for_run_phase(
            host.state,
            context_id=context_id,
            run_id=run_id,
            phase=phase,
        )
    except AssertionError as error:
        snapshot = await host.state.services.runtime.snapshot(
            RuntimeContextId(context_id)
        )
        run = snapshot.run(RuntimeRunId(run_id))
        terminal_step_errors = tuple(
            {
                "step_id": str(step.step_id),
                "error": (
                    None
                    if step.terminal is None or step.terminal.error is None
                    else step.terminal.error.developer.summary
                ),
            }
            for step in snapshot.steps_of(RuntimeRunId(run_id))
            if step.terminal is not None and step.terminal.error is not None
        )
        raise AssertionError(
            f"{error}; run_error={None if run.error is None else run.error.developer.summary!r}; "
            f"terminal_step_errors={terminal_step_errors!r}; "
            f"run_phase={run.phase.value}"
        ) from error


async def _result(host: _OpenHost, context_id: str) -> ContextCompletionReport:
    result = await wait_for_context_completion(host.client, ContextId(context_id))
    assert isinstance(result, Success), result
    return result.unwrap()


def _refusing_exits(monkeypatch: pytest.MonkeyPatch, refusal: _RefusedStepExit) -> None:
    submit = ContextSupervisor.submit

    async def refuse_exit(
        supervisor: ContextSupervisor,
        context_id: RuntimeContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if command.name == RUN_RECORD_STEP_EXIT:
            state = await supervisor.snapshot(context_id)
            run = state.run(command.data.run_id)
            creator = state.record.goal_signature.creator
            source_run_id = None if creator is None else creator.execution_id
            refusal.exit_attempts.append(
                (
                    str(context_id),
                    str(run.invocation.run_id),
                    command.data.terminal.kind,
                    None if source_run_id is None else str(source_run_id),
                )
            )
            refused = command.data.terminal.kind is StepTerminalKind.COMPLETED and (
                refusal.refusing is _Refusing.EVERY_COMPLETED_EXIT
                or (
                    refusal.refusing is _Refusing.A_CHILD_COMPLETED_EXIT
                    and source_run_id is not None
                    # Only the child's first execution; input reopens it after.
                    and len(state.runs) == 1
                )
            )
            if refused:
                refusal.offers[refusal.refusing] += 1
                if source_run_id is not None:
                    refusal.child_context_id = context_id
                raise _InjectedExitRefusal(
                    f"{_REFUSAL_MARKER}; context_id={context_id!r} "
                    f"run_id={run.invocation.run_id!r}"
                )
        return await submit(supervisor, context_id, command, deadline=deadline)

    monkeypatch.setattr(ContextSupervisor, "submit", refuse_exit)


async def _refused_root_run(
    host: _OpenHost, store_root: Path, refusal: _RefusedStepExit
) -> JsonObject:
    context_id, _, failed_run_id = await _create_context(
        host, "settle a Step whose terminal record is refused"
    )
    await _await_run_phase(host, context_id, failed_run_id, RunPhase.FAILED)
    failed_state = host.state.services.runtime.resident_state(
        RuntimeContextId(context_id)
    )
    failed_run = failed_state.run(RuntimeRunId(failed_run_id))
    failed_steps_state = failed_state.steps_of(RuntimeRunId(failed_run_id))
    failed_steps = await read_test_context_steps(store_root, context_id)
    return {
        "offers_at_failure": refusal.offers[_Refusing.EVERY_COMPLETED_EXIT],
        "run_id": failed_run_id,
        "phase": failed_run.phase.value,
        "error_summary": None
        if failed_run.error is None
        else failed_run.error.developer.summary,
        "result": (await _result(host, context_id)).model_dump(mode="json"),
        "step_terminal_error_summaries": [
            None
            if step.terminal is None or step.terminal.error is None
            else step.terminal.error.developer.summary
            for step in failed_steps_state
        ],
        "recorded_step_errors": [step.error for step in failed_steps],
    }


async def _parent_of_a_refused_child(
    host: _OpenHost, store_root: Path, refusal: _RefusedStepExit
) -> JsonObject:
    context_id, _, parent_run_id = await _create_context(
        host, "delegate to a child whose Step exit is refused"
    )
    await _await_run_phase(host, context_id, parent_run_id, RunPhase.WAITING)
    (child_entry,) = (
        entry
        for entry in host.state.services.runtime.state.contexts.entries
        if entry.intent.parent_context_id == RuntimeContextId(context_id)
    )
    child_state = await wait_for_context_state(
        host.state,
        context_id=str(child_entry.intent.context_id),
        predicate=lambda current: bool(current.runs)
        and current.runs[0].phase is RunPhase.FAILED,
        what="the child execution failing its refused Step exit",
    )
    child_run = child_state.runs[0]
    child_id = str(child_entry.intent.context_id)
    failed_goal = child_state.record.goal_outcome
    # The parent is woken by the child's failed result, sends it input that
    # reopens it, and parks on a timer.
    reopened = await wait_for_context_state(
        host.state,
        context_id=child_id,
        predicate=lambda current: len(current.runs) == 2
        and current.runs[-1].phase in {RunPhase.SUCCEEDED, RunPhase.FAILED},
        what="the reopened child settling",
    )
    assert reopened.record.goal_outcome is not None, reopened.record
    assert (
        reopened.record.goal_outcome.kind.value == ContextGoalStatus.RETURNED.value
    ), (
        reopened.record.goal_outcome,
        reopened.steps,
    )
    # The child's newer outcome wakes the parked parent; nothing nudges it.
    await wait_for_context_state(
        host.state,
        context_id=context_id,
        predicate=lambda current: current.record.goal_outcome is not None,
        what="the parent goal returning the recovered child value",
    )
    parent_result = await _result(host, context_id)
    recovered_child = await host.state.services.runtime.snapshot(
        child_entry.intent.context_id
    )
    assert recovered_child.runs[0] == child_run
    assert len(recovered_child.runs) == 2, "\n".join(
        f"parent-step summary={step.agent_summary!r} error={step.error!r}"
        for step in await read_test_context_steps(store_root, context_id)
    )
    output = await read_written_json_object(
        store_root, context_id, context="parent sees child refusal run output"
    )
    return {
        "parent_context_id": context_id,
        "offers": refusal.offers[_Refusing.A_CHILD_COMPLETED_EXIT],
        "child_phase": child_run.phase.value,
        "child_error_summary": None
        if child_run.error is None
        else child_run.error.developer.summary,
        "parent_result": parent_result.model_dump(mode="json"),
        "child_value": output["child_value"],
        "child_failure": output["child_failure"],
        "child_goal_before_recovery": None
        if failed_goal is None
        else failed_goal.kind.value,
    }


async def _refused_exits(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    refusal = _RefusedStepExit()
    _refusing_exits(monkeypatch, refusal)
    async with _open_host(store_root, monkeypatch, _TURNS) as host:
        observation: JsonObject = {
            "root": await _refused_root_run(host, store_root, refusal)
        }
        refusal.refusing = _Refusing.A_CHILD_COMPLETED_EXIT
        child_observation = await _parent_of_a_refused_child(host, store_root, refusal)
        observation["child"] = child_observation
        parent_context_id = RuntimeContextId(
            str(child_observation["parent_context_id"])
        )
        settled_parent = await host.state.services.runtime.snapshot(parent_context_id)
        refusal.refusing = _Refusing.NOTHING
        recovery_context_id, _, recovery_run_id = await _create_context(
            host, "start a fresh Run after the prior Run failed"
        )
        await _await_run_phase(
            host, recovery_context_id, recovery_run_id, RunPhase.SUCCEEDED
        )
        parent_after_recovery = await host.state.services.runtime.snapshot(
            parent_context_id
        )
        assert (
            parent_after_recovery.record.goal_outcome
            == settled_parent.record.goal_outcome
        )
        assert parent_after_recovery.runs == settled_parent.runs
        observation["recovery"] = {
            "run_id": recovery_run_id,
            "result": (await _result(host, recovery_context_id)).model_dump(
                mode="json"
            ),
        }
    return observation


async def _scenario(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _refused_exits(attempt_root, monkeypatch),
    )
    scenario = observation[name]
    assert isinstance(scenario, dict), name
    return scenario


@pytest.mark.anyio
async def test_a_refused_step_exit_fails_its_run_and_recovery_starts_a_new_run(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused Step exit fails its Run; recovery starts an ordinary new Run."""

    failed = await _scenario(module_temp_root, monkeypatch, "root")
    recovery = await _scenario(module_temp_root, monkeypatch, "recovery")

    assert failed["offers_at_failure"] == _EXIT_OFFERS
    assert failed["phase"] == RunPhase.FAILED.value
    summary = failed["error_summary"]
    assert isinstance(summary, str)
    assert _REFUSAL_MARKER in summary
    assert _InjectedExitRefusal.__name__ in summary
    failed_result = ContextCompletionReport.model_validate(failed["result"])
    assert failed_result.execution_error is not None
    assert failed_result.execution_error.code is ContextGoalErrorCode.INFRA_FAILURE, (
        failed_result
    )
    assert _REFUSAL_MARKER in failed_result.execution_error.message
    assert failed["step_terminal_error_summaries"] == [summary]
    recorded_step_errors = failed["recorded_step_errors"]
    assert isinstance(recorded_step_errors, list)
    assert len(recorded_step_errors) == 1, recorded_step_errors
    assert isinstance(recorded_step_errors[0], str)
    assert _REFUSAL_MARKER in recorded_step_errors[0]

    recovered = ContextCompletionReport.model_validate(recovery["result"])
    assert recovered.status is ContextGoalStatus.RETURNED, recovered.error
    assert recovered.output == {"restarted": True}
    assert recovery["run_id"] != failed["run_id"]


@pytest.mark.anyio
async def test_a_parent_waits_for_the_goal_after_its_child_execution_fails(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child's final failure reaches its parent; its newer result after input does too."""

    child = await _scenario(module_temp_root, monkeypatch, "child")

    assert child["offers"] == _EXIT_OFFERS
    assert child["child_phase"] == RunPhase.FAILED.value
    child_summary = child["child_error_summary"]
    assert isinstance(child_summary, str)
    assert _REFUSAL_MARKER in child_summary
    parent_result = ContextCompletionReport.model_validate(child["parent_result"])
    assert parent_result.status is ContextGoalStatus.RETURNED, parent_result.error
    assert child["child_goal_before_recovery"] == ContextGoalStatus.FAILED.value
    assert child["child_failure"] == ContextGoalErrorCode.INFRA_FAILURE.value
    assert child["child_value"] == {"child_recovered": True}
