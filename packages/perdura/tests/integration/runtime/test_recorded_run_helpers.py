"""Read a scripted Agent's result and prompt through the same helpers on both paths."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus
from helpers.execution_path import NATIVE_EXECUTION_ENVIRONMENT, native_execution
from helpers.queued_inference import execute_python_turn, written_report_return
from helpers.recorded_run import run_and_record
from perdura.primitive.identities import StepId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.anyio
@pytest.mark.parametrize("native", (False, True))
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script binds a literal inventory and writes it as a JSON report, with a constant result on both execution paths; it launches no process or dependency installation.",
)
async def test_recorded_run_retains_its_report_and_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    monkeypatch.setenv(NATIVE_EXECUTION_ENVIRONMENT, "1" if native else "0")
    task = "Record the inventory of five bolts."
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (
            execute_python_turn(
                "Writing the inventory.",
                'report = {"bolts": 5}\n' + written_report_return(return_value=True),
            ),
        ),
        task=task,
        capture_report=True,
    )

    assert run.result.status is RunOutcomeStatus.RETURNED, run.result.error
    assert run.result.output is True
    assert run.result.step_count == 1
    assert run.written_report == {"bolts": 5}
    if native_execution():
        call = run.state.code_runs.records[0]
        step_id = StepId(str(call.code_run_id))
    else:
        step_id = run.steps()[0].step_id
    prompt = await run.step_context(step_id)
    assert any(
        isinstance(message.content, str) and task in message.content
        for message in prompt.full_context
    )
