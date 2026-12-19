"""A Step that reaches its compute deadline fails as a Step that raises does.

A real Task runs code that binds names, mutates an earlier value, starts a
command and then does not end, once for each way code can fail to end. The
runtime raises into that code at the deadline: each Step commits a failed
terminal with the stop's fixed signature and a published namespace, and the
Step after it runs in the same process with everything the stopped Step bound.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from helpers.queued_inference import execute_python_turn
from helpers.recorded_run import RecordedRun, run_and_record
from helpers.tool_sandbox_lane_support import owned_context_permissions
from perdura.abi.execution.sandbox import StepDeadlineExceeded
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.execution.lost_process import lost_step_operations
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepTerminalKind,
)
from perdura.kernel.execution.sandbox_errors import (
    EXEC_DEADLINE_STOP_STEP_ERROR_LOCATION,
    is_dead_residency_error,
    is_exec_deadline_stop_error,
)
from perdura.sdk import (
    ContextExecutionStatus,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.sandbox")

# Every Step runs under this deadline, and a call gets only what it leaves above
# the five-second reporting reserve. The session start and the shell spawn
# before each nonterminating tail are real calls, and on a loaded two-CPU host a
# session start alone takes three seconds, so leave them about ten.
_COMPUTE_DEADLINE_SECONDS = 15.0
_STOP_GRACE_SECONDS = 5.0

_FIRST = execute_python_turn(
    "Binding what a later Step mutates.",
    """import os
process_id = os.getpid()
earlier = [1, 2, 3]
session = await shell.new_session()""",
)

# The spawned handle is not named `job`: that is a public module, and the
# surface inventory reads `job.get` in a program as a call on that module.
_BEFORE_THE_STOP = """kept = 1
def kept_function():
    return "kept"
earlier.append(99)
sleep_job = await session.spawn(["sleep", "30"], timeout=120).handle()
"""

_TAILS = {
    "a loop": "while True:\n    kept += 1",
    "a loop in a function": (
        "def spin():\n    count = 0\n    while True:\n        count += 1\nspin()"
    ),
    "a loop under except Exception": (
        "while True:\n    try:\n        kept += 1\n    except Exception:\n        pass"
    ),
    "a blocking sleep": "import importlib\nimportlib.import_module('time').sleep(600)",
    "a lock wait": (
        "import threading\nheld = threading.Lock()\nheld.acquire()\nheld.acquire()"
    ),
    "an awaited call in a loop": (
        "while True:\n"
        "    try:\n"
        "        await sleep_job\n"
        "    except Exception:\n"
        "        kept += 1"
    ),
}

_AFTER = execute_python_turn(
    "Reading what the stopped Step left.",
    """if os.getpid() != process_id:
    raise RuntimeError("the process was replaced")
if earlier[-1] != 99 or kept < 1 or kept_function() != "kept":
    raise RuntimeError("a binding of the stopped Step is missing")
return sleep_job.operation_id""",
)


def _configure(store_root: Path) -> None:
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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This deadline scenario composes fixed compute-stop tails with a namespace observation program; dynamic tails do not launch installers.",
)
async def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RecordedRun:
    """One Run: a Step that binds, one stopped Step per tail, then a reader."""

    store_root = tmp_path / "instance"
    _configure(store_root)
    return await run_and_record(
        store_root,
        monkeypatch,
        (
            _FIRST,
            *(
                execute_python_turn(f"Not ending in {name}.", _BEFORE_THE_STOP + tail)
                for name, tail in _TAILS.items()
            ),
            _AFTER,
        ),
        task="run past the compute deadline once per way of not ending",
        permissions=owned_context_permissions(),
    )


def test_the_stop_is_not_an_exception_subclass() -> None:
    assert not issubclass(StepDeadlineExceeded, Exception)
    assert issubclass(StepDeadlineExceeded, BaseException)


@pytest.mark.anyio
async def test_a_stopped_step_fails_in_place_and_keeps_its_bindings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _run(tmp_path, monkeypatch)

    assert run.result.execution_status is ContextExecutionStatus.IDLE, (
        run.result.execution_error
    )
    _first, *stopped_steps, after = run.steps()
    assert len(stopped_steps) == len(_TAILS), [step.seq for step in run.steps()]
    for tail, stopped in zip(_TAILS, stopped_steps, strict=True):
        assert stopped.terminal is not None, tail
        error = stopped.terminal.error
        assert error is not None, (tail, stopped.terminal)
        assert stopped.terminal.kind is StepTerminalKind.FAILED, (tail, error)
        assert error.category is ErrorCategory.RESOURCE_EXHAUSTED, (tail, error)
        assert error.location == EXEC_DEADLINE_STOP_STEP_ERROR_LOCATION, (tail, error)
        assert is_exec_deadline_stop_error(error), (tail, error)
        assert not is_dead_residency_error(error), (tail, error)
        assert error.expected is True, (tail, error)
        # The typed deadline failure reaches the Agent without fixing its prose.
        assert error.agent_sentence, (tail, error)
        # The namespace was published, as a failed Step's is.
        assert stopped.terminal.namespace_manifest_sha256 is not None, tail
        started = lost_step_operations(run.state.operations, stopped.step_id)
        assert any(
            record.handle_type == "ShellInvocationHandle" for record in started
        ), (tail, started)
    # The last Step ran in the same process and found every binding.
    assert after.terminal is not None
    assert after.terminal.kind is StepTerminalKind.COMPLETED, after.terminal.error
