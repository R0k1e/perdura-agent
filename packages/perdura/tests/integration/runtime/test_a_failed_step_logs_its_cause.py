"""A failed Step's cause is in the Host log, not only in the Step record.

A gate run that fails on a Step's error keeps only its log. The Host logged the
sandbox outcome by its type name, so a failed Step read `SandboxFailedOutcome`
and nothing else. The record the Agent is shown carries the exception, and the
log line that names the outcome now carries the same summary.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
from helpers.http_app import read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.tool_sandbox_lane_support import execute_agent_program
from loguru import logger

if TYPE_CHECKING:
    from loguru import Message

pytestmark = pytest.mark.contract_family("runtime.execution")

_FAILING_PROGRAM = execute_python_turn(
    "Failing on purpose.",
    """raise LookupError("the ledger has no row for this key")""",
)

_RETURN_PROGRAM = execute_python_turn(
    "Returning after the Step that failed.",
    return_expression('{"observed": True}'),
)


@contextmanager
def _logged_sandbox_failures() -> Iterator[list[dict[str, object]]]:
    failures: list[dict[str, object]] = []

    def record(message: Message) -> None:
        failure = message.record["extra"].get("sandbox_failure")
        if isinstance(failure, dict):
            failures.append(failure)

    sink_id = logger.add(record, level="DEBUG")
    try:
        yield failures
    finally:
        logger.remove(sink_id)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_failed_step_logs_the_summary_the_agent_is_shown(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    with _logged_sandbox_failures() as logged:
        lane_inference.load((_FAILING_PROGRAM, _RETURN_PROGRAM))
        run = await execute_agent_program(host.sdk, "fail one Step, then return")

        steps = await host.read(read_test_context_steps, run.context_id)
        recorded_errors = [step.error for step in steps if step.error is not None]
        assert len(recorded_errors) == 1, recorded_errors
        (recorded_error,) = recorded_errors
        assert "LookupError: the ledger has no row for this key" in recorded_error
        assert [failure.get("summary") for failure in logged] == [recorded_error]
