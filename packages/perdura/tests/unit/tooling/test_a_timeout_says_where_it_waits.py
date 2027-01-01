"""The time limit of a test names what it waited for in the log of the run."""

import subprocess
import sys
from pathlib import Path

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation import waiting_stacks

_WAITS_FOR_EVER = """
import asyncio

async def _nobody_answers():
    await asyncio.Event().wait()

async def _steps():
    await _nobody_answers()
    yield

async def _asks():
    async for _ in _steps():
        pass

def test_waits():
    async def both():
        await asyncio.gather(asyncio.create_task(_asks(), name="the asker"))
    asyncio.run(both())
"""


def test_a_worker_ended_by_the_limit_names_the_await_of_each_task(
    tmp_path: Path,
) -> None:
    (tmp_path / "test_waits.py").write_text(_WAITS_FOR_EVER, encoding="utf-8")
    environment = subprocess_environment()
    environment["PYTHONPATH"] = str(Path(waiting_stacks.__file__).parent)

    run = subprocess.run(  # noqa: S603  # nosec B603 - fixed arguments
        [
            *(sys.executable, "-m", "pytest", "-p", "waiting_stacks"),
            *("-n", "1", "--timeout", "1", "--timeout-method", "thread"),
            *("--rootdir", str(tmp_path), str(tmp_path / "test_waits.py")),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )

    assert run.returncode == 1, run.stdout
    assert "Timeout after 1 s: test_waits.py::test_waits" in run.stderr
    waits = run.stderr.partition("Task 'the asker'")[2]
    assert "in _asks" in waits
    assert waits.index("in _asks") < waits.index("in _steps")
    assert waits.index("in _steps") < waits.index("in _nobody_answers")
