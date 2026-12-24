"""A run whose last program did not finish never reads as returned.

The scripted model answers a report program with text whatever became of it,
so only the program's settlement tells a test that its report is missing.
"""

from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.recorded_run import run_and_record
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


@pytest.mark.parametrize(
    ("ending", "told"),
    (
        ("raise LookupError('no such package')", ("is failed", "no such package")),
        ("import os; os._exit(3)", ("is interrupted",)),
    ),
    ids=("raised", "process-lost"),
)
async def test_a_run_says_how_its_last_program_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
    told: tuple[str, ...],
) -> None:
    program = execute_python_turn(
        "Write the report.", f"{ending}\n{return_expression()}"
    )
    async with scripted_agent_host(
        store_root=tmp_path / "instance", monkeypatch=monkeypatch, responses=(program,)
    ) as (client, inference):
        with pytest.raises(AssertionError) as raised:
            await execute_agent_program(client, "write a report", inference=inference)
    assert all(part in str(raised.value) for part in told)


async def test_a_finished_program_is_not_read_as_a_failure_on_purpose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (execute_python_turn("Calculate.", "3"), "Finished."),
        task="calculate three",
    )
    assert recorded.result.error is None
    with pytest.raises(AssertionError, match="did not fail"):
        recorded.result.after_failed_program()
