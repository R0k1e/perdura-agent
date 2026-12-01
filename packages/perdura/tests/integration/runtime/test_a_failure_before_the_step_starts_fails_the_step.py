"""A failure before a Step's code starts fails that Step at once.

Each Run first breaks one link that carries an exec command into the sandbox
step flow, from code running in the sandbox itself, then submits a victim Step
across the broken link and a final Step that must still run. The victim Step has
a short compute deadline, so a Step that ended only at its deadline would read as
a resource timeout; the assertions are that it fails with another code and that
the next Step runs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from helpers.queued_inference import ExecutePythonTurn, execute_python_turn
from helpers.recorded_run import RecordedRun, run_and_record
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.execution.models import ErrorCategory, StepError
from perdura.kernel.run.projections import StepProjection
from perdura.sdk import ContextExecutionStatus

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_COMPUTE_DEADLINE_SECONDS = 20.0
_STOP_GRACE_SECONDS = 1.0

_VICTIM = execute_python_turn("Running the victim Step.", 'print("victim-ran")')
_RETURN = execute_python_turn("Returning.", 'return "recovered"')


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a fixed in-process binding replacement runs in the sandbox; no package manager is invoked.",
)
def _sabotage(body: str) -> ExecutePythonTurn:
    return execute_python_turn("Breaking one link in this sandbox.", body)


# The sandbox's own command module and bootstrap module are reached through
# their public names, so each break replaces one binding in place.
_DISPATCH_RAISES = """import sys
from perdura.infra.runtime.sandbox.bootstrap_commands import dispatch_command
def boom(*args):
    raise RuntimeError("injected dispatch failure")
for value in dispatch_command.__globals__.values():
    if isinstance(value, dict) and "exec" in value and callable(value["exec"]):
        value["exec"] = boom
print("sabotaged")
"""

_WIRE = """import json, sys
class Wire:
    def __getattr__(self, name):
        return getattr(json, name)
    def loads(self, raw, *args, **kwargs):
        if b'"type": "exec"' in raw:
            raise FAILURE
        return json.loads(raw, *args, **kwargs)
for module in list(sys.modules.values()):
    scope = vars(module)
    if "dispatch_command" in scope and "main" in scope and "json" in scope:
        scope["json"] = Wire()
print("sabotaged")
"""

_EXEC_FRAME_UNREADABLE = _WIRE.replace(
    "FAILURE", 'json.JSONDecodeError("injected", "x", 0)'
)
_EXEC_FRAME_RAISES = _WIRE.replace("FAILURE", 'RuntimeError("injected wire failure")')

_PORTAL_FAILS = """from perdura.infra.runtime.sandbox.bootstrap_commands import dispatch_command
scope = dispatch_command.__globals__
real = scope["greenback"]
class Portal:
    async def with_portal_run(*args):
        scope["greenback"] = real
        raise RuntimeError("injected portal failure")
scope["greenback"] = Portal
print("sabotaged")
"""


def _failed(step: StepProjection) -> StepError:
    assert step.terminal is not None
    assert step.terminal.error is not None, step.terminal
    return step.terminal.error


async def _run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sabotage: ExecutePythonTurn
) -> RecordedRun:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "step_execution": {
                        "runtime_operation_timeout_seconds": _COMPUTE_DEADLINE_SECONDS,
                        "compute_stop_grace_seconds": _STOP_GRACE_SECONDS,
                        "decision_phase_timeout_seconds": 60.0,
                    }
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return await run_and_record(
        store_root,
        monkeypatch,
        (sabotage, _VICTIM, _RETURN),
        task="break a link, then run a Step across it",
    )


@pytest.mark.parametrize(
    "sabotage",
    [
        pytest.param(_DISPATCH_RAISES, id="exec_dispatch_raises"),
        pytest.param(_EXEC_FRAME_UNREADABLE, id="exec_frame_unreadable"),
        pytest.param(_EXEC_FRAME_RAISES, id="exec_frame_decoding_raises"),
        pytest.param(_PORTAL_FAILS, id="step_flow_never_starts"),
    ],
)
@pytest.mark.anyio
async def test_a_failure_before_the_step_flow_fails_the_step_not_its_deadline(
    sabotage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await _run(tmp_path, monkeypatch, _sabotage(sabotage))

    assert run.result.execution_status is ContextExecutionStatus.IDLE, (
        run.result.execution_error
    )
    _prepared, victim, final = run.steps()
    error = _failed(victim)
    assert error.category is not ErrorCategory.RESOURCE_EXHAUSTED, error
    assert str(_COMPUTE_DEADLINE_SECONDS) not in error.agent_sentence, error
    assert final.terminal is not None
    assert final.terminal.error is None
