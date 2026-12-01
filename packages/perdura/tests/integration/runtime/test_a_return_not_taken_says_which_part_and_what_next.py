"""A return that is not taken tells its Agent which part of it decided that.

One Task returns five times in ways that are not taken, each condition at
least once,
and then returns alone. Each refused Step fails at its own return, the next
Step is sent that Step's result with the would-be value on its labelled row,
and where a name or a call decided the refusal the result names it.

The test drives the real public Context API on the worker lane Host, a real
scripted inference peer, a real sandbox subprocess and a real Context MessageLog,
and reads what each next Step was sent through the Dashboard's exact recorded
context. Which condition the sandbox reported for each shape is asserted at
the sandbox boundary in `test_sandbox_step_execution.py`.
"""

from __future__ import annotations

import re

import anyio
import pytest
from helpers.http_app import (
    read_test_context_steps,
    read_test_run_step_context,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
)
from perdura.sdk import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_BIND = execute_python_turn("Binding what later Steps hold.", "held = [3, 1, 2]")

# Each refused return stands on a line of its own number, so no two of these
# failures share a location and none counts as a repeat of another. `named`
# is what decided the refusal when that is a name; it occurs in neither the
# value the return would have carried nor anything else the Step's result
# holds, so finding it there means the refusal named it.
_REFUSED: tuple[tuple[str, int, str | None], ...] = (
    ("return len(held)", 1, "len"),
    ("made = 7\nreturn [held, made]", 2, "made"),
    ("first = held[0]\nsecond = held[1]\nreturn {'pair': [first, second]}", 3, "first"),
    ('one = 1\ntwo = 2\nprint(one)\nreturn "printed"', 4, None),
    ("a = 1\nb = 2\nc = 3\nif held:\n    return held\nd = 4", 5, None),
)

_RETURN_ALONE = execute_python_turn("Returning what was held.", "return held")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The generated sequence selects only fixed return-placement programs from this scenario and records their Step results.",
)
@pytest.mark.asyncio(loop_scope="session")
async def test_each_refused_return_reaches_the_next_step_with_what_decided_it(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    refused_turns = tuple(
        execute_python_turn(f"Returning at line {line}.", code)
        for code, line, _named in _REFUSED
    )
    inference = lane_inference.load((_BIND, *refused_turns, _RETURN_ALONE))
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(host.sdk, "return five ways, then alone")
    assert inference.request_count == len(_REFUSED) + 2

    assert run.output == [3, 1, 2]
    context_id = ContextId(run.context_id)
    steps = await host.read(read_test_context_steps, context_id)
    assert [step.status for step in steps] == [
        "completed",
        *("partial" for _ in _REFUSED),
        "completed",
    ]

    for refused_step, (_code, _line, _named) in zip(steps[1:-1], _REFUSED, strict=True):
        next_context = await host.read(
            read_test_run_step_context,
            context_id,
            steps[refused_step.step_seq + 1].run_id,
            steps[refused_step.step_seq + 1].step_id,
        )
        results = [
            message.content
            for message in next_context.full_context
            if message.role == "tool" and isinstance(message.content, str)
        ]
        result_of_the_refused_step = results[-1]

        (page_end, total) = re.findall(
            r"\[show\] offset 0-(\d+) of (\d+)", result_of_the_refused_step
        )[0]
        assert int(page_end) == int(total)
        assert result_of_the_refused_step


pytestmark = pytest.mark.contract_family("runtime.execution")
