"""Code that fails on a variable hiding a runtime name is told how to repair it.

The Agent may use any runtime name for a variable of its own. The runtime name
is then hidden, and the Python error of the next call through it names neither
the cause nor the way back, so the failed CodeRun's settlement does.
"""

from __future__ import annotations

import re

import pytest
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.execution")


def _repairs(detail: str) -> list[str]:
    """The statements a settlement offers the Agent to run."""

    return re.findall(r"`(del \w+)`", detail)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_call_through_a_hidden_runtime_name_names_the_repair(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load(
        (
            execute_python_turn("Keep the messages.", "comms = []\ntime = 1"),
            execute_python_turn("Use the messages.", "await comms.list_channels()"),
            execute_python_turn("Read the clock.", "time()"),
            execute_python_turn("Fail on something else.", "[].missing"),
            execute_python_turn("Take the name back.", "del comms"),
            execute_python_turn(
                "Use the runtime name again.",
                "restored = type(comms).__name__\n" + return_expression("restored"),
            ),
        )
    )
    run = await execute_agent_program(host.sdk, "hide a runtime name, then repair it")

    state = await host.read(read_test_context_state, ContextId(run.context_id))
    hidden, called, other = (
        settled.detail
        for settled in state.code_runs.settled
        if settled.outcome is CodeRunOutcome.FAILED
    )
    assert hidden.startswith("AttributeError:")
    assert _repairs(hidden) == ["del comms"]
    assert called.startswith("TypeError:")
    assert _repairs(called) == ["del time"]
    assert other.startswith("AttributeError:")
    assert _repairs(other) == []
    # The repair the first failure names brought the runtime name back.
    assert run.output not in (None, "list")
