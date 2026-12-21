"""A top-level bound name lasts across code calls, including an underscore and a failed call.

Every test here drives the real public Context API on the worker lane Host, its
scripted inference peer, and a real sandbox subprocess.
"""

from __future__ import annotations

import anyio
import pytest
from helpers.execution_path import native_execution
from helpers.http_app import read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
)
from perdura.sdk import ContextId

_BIND_Q2 = execute_python_turn(
    "Binding _q2.",
    """_q2 = 1""",
)

_BIND_Q2_THEN_FAIL = execute_python_turn(
    "Binding _q2 then failing.",
    """_q2 = 1
raise RuntimeError("boom")""",
)

_RETURN_Q2 = execute_python_turn(
    "Returning the bound name.",
    return_expression("_q2"),
)


@pytest.mark.asyncio(loop_scope="session")
async def test_an_underscore_binding_is_readable_on_the_next_step(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    inference = lane_inference.load((_BIND_Q2, _RETURN_Q2))
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(
            host.sdk,
            "a bound underscore name lasts",
            permissions=owned_context_permissions(),
        )
    assert inference.request_count == 2 + int(native_execution())

    assert run.output == 1
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert [step.status for step in steps] == ["succeeded", "succeeded"]


@pytest.mark.asyncio(loop_scope="session")
async def test_a_failed_step_keeps_an_underscore_binding_for_the_next_step(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    inference = lane_inference.load((_BIND_Q2_THEN_FAIL, _RETURN_Q2))
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(
            host.sdk,
            "a failed step keeps a bound underscore name",
            permissions=owned_context_permissions(),
        )
    assert inference.request_count == 2 + int(native_execution())

    assert run.output == 1
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert [step.status for step in steps] == ["failed", "succeeded"]


pytestmark = pytest.mark.contract_family("runtime.namespace")
