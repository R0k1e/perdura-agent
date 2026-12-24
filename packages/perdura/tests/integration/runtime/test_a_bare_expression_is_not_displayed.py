"""A bare expression in a CodeRun is evaluated and displays nothing.

Code is a Python module body: a top-level expression statement evaluates its
value and writes nothing. Only text the code writes reaches the CodeRun's
output, and the last expression is the CodeRun's value.

Every test here drives the real public Context API on the worker lane Host, its
scripted inference peer, a real sandbox subprocess and a real Context
MessageLog, and reads each CodeRun from the Context's settled CodeRuns.
"""

from __future__ import annotations

import anyio
import pytest
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.kernel.context.code_run_state import CodeRunOutcome

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_ANSWER = "Not determinable from the conversation"
_FACTS = {"verdict": "not determinable"}


@pytest.mark.asyncio(loop_scope="session")
async def test_a_bare_name_writes_nothing_and_a_later_print_does(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    """The probe's sequence: bind, name the value alone, print it, end with it."""

    responses = (
        execute_python_turn("Binding the answer.", f"answer = {_ANSWER!r}"),
        execute_python_turn("Naming the answer.", "answer"),
        execute_python_turn("Printing the answer.", "print(answer)"),
        execute_python_turn("Ending with the answer.", return_expression("answer")),
    )
    inference = lane_inference.load(responses)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(host.sdk, "name, print, then end with it")
    # The scripted server answers the last CodeRun itself.
    assert inference.request_count == 5

    assert run.output == _ANSWER
    settled = run.state.code_runs.settled
    assert [item.outcome for item in settled] == [CodeRunOutcome.SUCCEEDED] * 4
    assert [item.stdout_tail for item in settled] == ["", "", f"{_ANSWER}\n", ""]
    assert settled[1].value_excerpt == repr(_ANSWER)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The parametrized programs are fixed namespace-expression probes; their opaque parameter represents test source with no environment bootstrap.",
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("named", "code", "output"),
    [
        (
            "a name",
            f"answer = {_ANSWER!r}\nanswer\n{return_expression('answer')}",
            _ANSWER,
        ),
        (
            "a subscript, an attribute and a name",
            f"facts = {_FACTS!r}\nfacts['verdict']\nfacts.keys\n{return_expression('facts')}",
            _FACTS,
        ),
    ],
    ids=["a-name", "a-subscript-an-attribute-and-a-name"],
)
async def test_the_last_of_several_bare_expressions_is_the_value(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    named: str,
    code: str,
    output: object,
) -> None:
    """Earlier bare expressions write nothing and do not become the value."""

    inference = lane_inference.load(
        (execute_python_turn("Naming the value and ending with it.", code),)
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(host.sdk, f"name {named} then end with it")
    assert inference.request_count == 2

    assert run.output == output
    (settled,) = run.state.code_runs.settled
    assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
    assert settled.stdout_tail == ""


pytestmark = pytest.mark.contract_family("runtime.execution")
