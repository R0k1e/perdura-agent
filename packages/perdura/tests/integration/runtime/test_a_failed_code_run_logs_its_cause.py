"""A failed CodeRun's cause is in the Host log, not only in its settlement.

A gate run that fails on an Agent's code error keeps only its log, so the Host
writes one line naming the Context, the CodeRun and the cause the Agent is shown.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.tool_sandbox_lane_support import execute_agent_program
from loguru import logger
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

if TYPE_CHECKING:
    from loguru import Message

pytestmark = pytest.mark.contract_family("runtime.execution")

_FAILING_PROGRAM = execute_python_turn(
    "Failing on purpose.",
    """raise LookupError("the ledger has no row for this key")""",
)

_RETURN_PROGRAM = execute_python_turn(
    "Returning after the code that failed.",
    return_expression('{"observed": True}'),
)


@contextmanager
def _logged_code_run_failures() -> Iterator[list[str]]:
    lines: list[str] = []

    def record(message: Message) -> None:
        text = message.record["message"]
        if text.startswith("CodeRun failed;"):
            lines.append(text)

    sink_id = logger.add(record, level="DEBUG")
    try:
        yield lines
    finally:
        logger.remove(sink_id)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_failed_code_run_logs_the_cause_the_agent_is_shown(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    with _logged_code_run_failures() as logged:
        lane_inference.load((_FAILING_PROGRAM, _RETURN_PROGRAM))
        run = await execute_agent_program(host.sdk, "fail one CodeRun, then return")

        state = await host.read(read_test_context_state, ContextId(run.context_id))
        (failed,) = (
            settled
            for settled in state.code_runs.settled
            if settled.outcome is CodeRunOutcome.FAILED
        )
        assert "LookupError: the ledger has no row for this key" in failed.detail
        # The shared Host runs other tests' Contexts beside this one.
        assert [line for line in logged if f"context_id={run.context_id} " in line] == [
            f"CodeRun failed; context_id={run.context_id} "
            f"code_run_id={failed.claim.code_run_id} "
            f"cause={' '.join(failed.detail.split())}"
        ]
