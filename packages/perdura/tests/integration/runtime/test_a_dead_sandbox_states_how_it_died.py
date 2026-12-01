"""A Step whose sandbox died, or was killed at its deadline, states how.

Real Tasks run code that prints and then kills its own process, or outlasts a
short compute deadline. The committed failure keeps the fixed signature the
consecutive-failure ceiling and the residency recovery match, and beside it
states the exit and the bound to the Agent; what the code printed is the
Step's own recorded output. The next Step's prompt holds that statement.
"""

from __future__ import annotations

import signal
from pathlib import Path

import pytest
import yaml
from helpers.queued_inference import ExecutePythonTurn, execute_python_turn
from helpers.recorded_run import RecordedRun, run_and_record
from helpers.runtime_budgets import DEFAULT_MAX_SYSTEM_RECOVERY_RESTARTS
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.execution.execution_identity import derive_step_terminal_message_id
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepTerminalKind,
)
from perdura.kernel.execution.sandbox_errors import (
    EXEC_DEADLINE_STEP_ERROR_LOCATION,
    EXEC_DEADLINE_STEP_ERROR_SUMMARY,
    SANDBOX_DEATH_STEP_ERROR_LOCATION,
    SANDBOX_DEATH_STEP_ERROR_SUMMARY,
    is_dead_residency_error,
)
from perdura.kernel.run.projections import StepProjection
from perdura.sdk import ContextExecutionStatus

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_PRINTED_BEFORE_THE_SIGNAL = "printed-before-the-signal"
_PRINTED_BEFORE_THE_DEADLINE = "printed-before-the-deadline"
# The compute deadline and the grace before the kill, set through the Instance
# Step-execution settings production reads. Every Step's code makes a call at
# its start, so the deadline stays above the reserve plus the minimum a call
# needs to run at all inside a Step (`syscall_budget`, 6 s together).
_COMPUTE_DEADLINE_SECONDS = 8.5
_STOP_GRACE_SECONDS = 1.0

_RETURN = execute_python_turn("Returning after the failure.", 'return "recovered"')


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a test-selected signal name is inserted into the fixed print-and-self-signal program; no package manager is invoked.",
)
def _dies_by(signal_name: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Printing, then ending this process.",
        f"""import os, signal, sys
print("{_PRINTED_BEFORE_THE_SIGNAL}")
sys.stdout.flush()
if signal.{signal_name} == signal.SIGQUIT:
    # Noninteractive launchers may inherit SIGQUIT ignored from their shell.
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)
os.kill(os.getpid(), signal.{signal_name})""",
    )


# The same code every Step, so a repeated death is a repeated observation: the
# signal is chosen by how many deaths the working directory has already seen.
_DIES_BY_THE_NEXT_SIGNAL = execute_python_turn(
    "Printing, then ending this process.",
    """import os, signal, sys
order = [signal.SIGKILL, signal.SIGTERM, signal.SIGABRT, signal.SIGQUIT]
seen = len(open("deaths").read()) if os.path.exists("deaths") else 0
with open("deaths", "a") as marker:
    marker.write("x")
print("printed-before-the-signal")
sys.stdout.flush()
chosen = order[seen % len(order)]
if chosen == signal.SIGQUIT:
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)
os.kill(os.getpid(), chosen)""",
)


# Ignores the timer signal that raises the deadline's stop into the code, so
# no stop is ever raised and only the kill that follows the grace ends it.
# Catching the raised stop cannot promise that: a tick that lands on the loop's
# jump back, outside the handler, ends the code by the stop instead, which is
# the other, kept-process outcome.
_OUTLASTS_THE_DEADLINE = execute_python_turn(
    "Printing, then computing past the deadline.",
    f"""import signal, sys
signal.signal(signal.SIGALRM, signal.SIG_IGN)
print("{_PRINTED_BEFORE_THE_DEADLINE}")
sys.stdout.flush()
while True:
    pass""",
)


def _failed(step: StepProjection) -> StepError:
    assert step.terminal is not None
    assert step.terminal.error is not None, step.terminal
    return step.terminal.error


def _printed(step: StepProjection) -> str:
    assert step.execution is not None
    return step.execution.text_output.display


def _assert_exact_execution_origins(run: RecordedRun) -> None:
    for step in run.steps():
        invocation = run.state.run(step.run_id)
        assert invocation.attempt is not None
        assert step.context_id == run.context_id
        assert step.attempt <= invocation.attempt
        assert step.terminal_message_id == derive_step_terminal_message_id(
            step.started_message_id
        )
        if step.execution is None:
            continue
        runtime = step.execution.runtime_context.decode()
        assert (runtime.context_id, runtime.run_id, runtime.step_id, runtime.step) == (
            run.context_id,
            step.run_id,
            step.step_id,
            step.seq,
        )


async def _statement_reached_the_next_step(
    run: RecordedRun, error: StepError, printed: str, *, next_step: int
) -> None:
    results = await run.call_results(run.steps()[next_step].step_id)
    assert any(error.agent_sentence in result for result in results), (
        next_step,
        results,
    )
    assert any(printed in result for result in results), (next_step, results)


@pytest.mark.anyio
async def test_a_dead_sandbox_states_its_signal_and_a_deadline_kill_its_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One Run: a sandbox that kills itself, then a Step killed at its deadline.

    Each failure is stated on its own Step, what each Step printed is that
    Step's own output, and each statement reaches the Step after it.
    """

    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "step_execution": {
                        "runtime_operation_timeout_seconds": (
                            _COMPUTE_DEADLINE_SECONDS
                        ),
                        "compute_stop_grace_seconds": _STOP_GRACE_SECONDS,
                        "decision_phase_timeout_seconds": 60.0,
                    }
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    run = await run_and_record(
        store_root,
        monkeypatch,
        (_dies_by("SIGKILL"), _OUTLASTS_THE_DEADLINE, _RETURN),
        task="end the sandbox process once, then compute past the deadline once",
    )

    assert run.result.execution_status is ContextExecutionStatus.IDLE, (
        run.result.execution_error
    )
    _assert_exact_execution_origins(run)
    died, killed, _recovered = run.steps()

    # The sandbox that ended itself states its signal.
    death = _failed(died)
    assert death.category is ErrorCategory.SANDBOX_FAILED, ("signal", death)
    assert death.location == SANDBOX_DEATH_STEP_ERROR_LOCATION, death.developer.summary
    assert death.developer.summary == SANDBOX_DEATH_STEP_ERROR_SUMMARY, (
        "signal",
        death,
    )
    assert is_dead_residency_error(death), ("signal", death)
    assert death.expected is True, ("signal", death)
    assert signal.SIGKILL.name in death.agent_sentence, ("signal", death)
    assert _PRINTED_BEFORE_THE_SIGNAL in _printed(died), ("signal", _printed(died))
    # The sandbox's own stderr and the instance's paths are not the Agent's.
    assert str(run.store_root) not in death.agent_sentence, ("signal", death)
    await _statement_reached_the_next_step(
        run, death, _PRINTED_BEFORE_THE_SIGNAL, next_step=1
    )

    # The Step killed at its deadline states the bound that applied.
    deadline = _failed(killed)
    assert deadline.category is ErrorCategory.RESOURCE_EXHAUSTED, ("deadline", deadline)
    assert deadline.location == EXEC_DEADLINE_STEP_ERROR_LOCATION, (
        "deadline",
        deadline,
    )
    assert deadline.developer.summary == EXEC_DEADLINE_STEP_ERROR_SUMMARY, (
        "deadline",
        deadline,
    )
    assert is_dead_residency_error(deadline), ("deadline", deadline)
    assert deadline.expected is True, ("deadline", deadline)
    assert f"{_COMPUTE_DEADLINE_SECONDS:g}" in deadline.agent_sentence, (
        "deadline",
        deadline,
    )
    assert deadline.agent_sentence != deadline.developer.summary, ("deadline", deadline)
    assert _PRINTED_BEFORE_THE_DEADLINE in _printed(killed), (
        "deadline",
        _printed(killed),
    )
    await _statement_reached_the_next_step(
        run, deadline, _PRINTED_BEFORE_THE_DEADLINE, next_step=2
    )


@pytest.mark.anyio
async def test_deaths_by_different_signals_are_one_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals = (signal.SIGKILL, signal.SIGTERM, signal.SIGABRT, signal.SIGQUIT)
    # A Run ended by the limit may be restarted by system recovery, so the
    # script holds the same deaths for every attempt it could make.
    attempts = DEFAULT_MAX_SYSTEM_RECOVERY_RESTARTS + 1
    write_runtime_overlay(
        tmp_path / "instance", {"step_execution": {"max_steps_without_progress": 3}}
    )
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_DIES_BY_THE_NEXT_SIGNAL,) * (len(signals) * attempts),
        task="end the sandbox process four ways",
    )

    assert run.result.execution_status is ContextExecutionStatus.FAILED
    _assert_exact_execution_origins(run)
    first_attempt = run.steps()[: len(signals)]
    assert len({step.attempt for step in first_attempt}) == 1
    errors = [_failed(step) for step in first_attempt]
    assert {error.location for error in errors} == {SANDBOX_DEATH_STEP_ERROR_LOCATION}
    assert {error.category for error in errors} == {ErrorCategory.SANDBOX_FAILED}
    for error, each in zip(errors, signals, strict=True):
        assert each.name in error.agent_sentence
    assert errors[0].agent_sentence != errors[1].agent_sentence
    assert {error.developer.summary for error in errors} == {
        SANDBOX_DEATH_STEP_ERROR_SUMMARY
    }
    # Four statements, one observation: the first is new, and the third repeat
    # reached the no-progress limit and ended the attempt.
    assert [step.terminal.kind for step in first_attempt if step.terminal] == [
        StepTerminalKind.FAILED
    ] * len(signals)
    assert [
        step.terminal.progress.streak
        for step in first_attempt
        if step.terminal and step.terminal.progress
    ] == [0, 1, 2, 3]
