"""The Step after a failed Maintenance Step reads why that Step failed.

A real Task runs under a one-turn observation window, which admits a
Maintenance Step after its second Step. The scripted model answers that Step
with code that does not parse. Its report is settled in the Maintenance lane
and is in no Step's inbox, and the next NORMAL Step replays the call: the
result of that call states the refusal. A Maintenance Step that completes
leaves nothing in the NORMAL Step.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.queued_inference import ScriptedTurn, SeveralCallsTurn, execute_python_turn
from helpers.recorded_run import RecordedRun, run_and_record
from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.execution.execution_identity import derive_step_report_message_id
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.kernel.execution.step_decision import COMPLETION_PARSE_ERROR_LOCATION
from perdura.kernel.run.answered_call import answered_call_for_step
from perdura.kernel.run.projections import StepProjection
from perdura.sdk import ContextExecutionStatus

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.xdist_group("special-step-failure-is-read"),
    pytest.mark.contract_family("runtime.execution"),
]

# A one-turn window crosses the ordinary ceiling after the second Step, which
# asks for a Maintenance Step (MAINT-001) as the Task's third.
_ONE_TURN_WINDOW = ("--observation-window", "1", "--observation-window-ceiling", "1")
_MAINTENANCE_ONLY_OUTPUT = "printed-by-the-maintenance-step"

_PRINT = execute_python_turn("Printing one line.", 'print("a line of progress")')
_RETURN = execute_python_turn("Returning.", 'return "done"')
_DOES_NOT_PARSE = execute_python_turn("Maintaining.", "first = 1\n    second = 2")
_PRINTS_AND_COMPLETES = execute_python_turn(
    "Maintaining.", f'print("{_MAINTENANCE_ONLY_OUTPUT}")'
)


async def _run_with_a_maintenance_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    maintenance_turn: ScriptedTurn,
) -> tuple[RecordedRun, StepProjection, StepProjection]:
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_PRINT, _PRINT, maintenance_turn, _RETURN),
        task="take two Steps, be maintained, and return",
        settings=_ONE_TURN_WINDOW,
    )
    assert run.result.execution_status is ContextExecutionStatus.IDLE, (
        run.result.execution_error
    )
    steps = run.steps()
    (maintenance,) = (step for step in steps if step.mode is StepMode.MAINTENANCE)
    following = steps[int(maintenance.seq) + 1]
    assert following.mode is StepMode.NORMAL
    return run, maintenance, following


@pytest.mark.anyio
async def test_the_next_step_reads_why_a_maintenance_step_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, maintenance, following = await _run_with_a_maintenance_step(
        tmp_path, monkeypatch, _DOES_NOT_PARSE
    )

    assert maintenance.terminal is not None
    assert maintenance.terminal.kind is StepTerminalKind.FAILED
    refusal = maintenance.terminal.error
    assert refusal is not None
    assert refusal.location == COMPLETION_PARSE_ERROR_LOCATION

    results = await run.call_results(following.step_id)
    # The next Step reads the sentence the refusal states for its Agent; the
    # summary stays the log text.
    assert refusal.expected
    assert refusal.agent_sentence != refusal.developer.summary
    assert any(refusal.agent_sentence in result for result in results), results

    # The report was settled in its own lane: no Step was given it as input,
    # and nothing of it is left pending for the Task.
    assert maintenance.terminal_message_id is not None
    settled_in_its_own_lane = derive_step_report_message_id(
        maintenance.terminal_message_id
    )
    assert run.state.inbox.has_frame(settled_in_its_own_lane)
    assert settled_in_its_own_lane not in following.inbox_message_ids
    assert {
        delivery.phase.value
        for delivery in run.state.inbox.deliveries_of_message(settled_in_its_own_lane)
    } == {"consumed"}


@pytest.mark.anyio
async def test_a_completed_maintenance_step_leaves_nothing_in_the_next_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, maintenance, following = await _run_with_a_maintenance_step(
        tmp_path, monkeypatch, _PRINTS_AND_COMPLETES
    )

    assert maintenance.terminal is not None
    assert maintenance.terminal.kind is StepTerminalKind.COMPLETED
    results = await run.call_results(following.step_id)
    carrying_the_maintenance_output = [
        result for result in results if _MAINTENANCE_ONLY_OUTPUT in result
    ]
    assert carrying_the_maintenance_output == []


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The finish parameter selects fixed maintenance/return syntax after namespace assignments; no command or environment is acquired.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    "finish", ["return kept", "raise RunFailed('maintenance cannot finish a Run')"]
)
async def test_maintenance_keeps_its_namespace_without_finishing_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finish: str
) -> None:
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (
            execute_python_turn("Keep a name.", "obsolete = 1\nprint(obsolete)"),
            _PRINT,
            execute_python_turn("Update names.", "del obsolete\nkept = 42\n" + finish),
            execute_python_turn("Use the maintained namespace.", "return kept"),
        ),
        task="keep a maintenance namespace",
        settings=_ONE_TURN_WINDOW,
    )
    assert run.result.execution_status is ContextExecutionStatus.IDLE, (
        run.result.execution_error
    )
    assert run.result.output == 42
    (maintenance,) = (step for step in run.steps() if step.mode is StepMode.MAINTENANCE)
    assert maintenance.terminal is not None
    assert maintenance.terminal.kind is StepTerminalKind.COMPLETED
    assert maintenance.terminal.namespace_manifest_sha256 is not None


@pytest.mark.anyio
async def test_a_completed_special_step_reports_calls_that_did_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, maintenance, following = await _run_with_a_maintenance_step(
        tmp_path, monkeypatch, SeveralCallsTurn("", ("kept = 1", "kept = 2"))
    )
    assert maintenance.terminal is not None
    assert maintenance.terminal.kind is StepTerminalKind.COMPLETED
    answered = answered_call_for_step(
        run.state, following, call_step=maintenance.seq, visible_messages=()
    )
    assert answered is not None
    assert answered[1].completion_notice is not None
    assert answered[1].completion_notice.strip()
