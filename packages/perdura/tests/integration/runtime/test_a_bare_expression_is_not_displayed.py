"""A bare expression statement in a Step is evaluated and displays nothing.

A Step body is a Python module body, so a top-level expression statement
evaluates its value and discards it. Only text the code writes reaches the
Step's output, and only a top-level return delivers the Context's result.

Every test here drives the real public Context API on the worker lane Host, its
scripted inference peer, a real sandbox subprocess and a real Context
MessageLog, and reads each Step through the Dashboard's Step records.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import anyio
import pytest
from helpers.http_app import (
    read_test_context_state,
    read_test_context_step_detail,
    read_test_context_steps,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.contracts.dashboard.code_runs import DashboardCodeRunDetailView
from perdura.kernel.execution.execution_identity import derive_step_report_message_id
from perdura.kernel.execution.step_report import StepReport
from perdura.primitive.identities import ContextId as InternalContextId
from perdura.sdk import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_ANSWER = "Not determinable from the conversation"
_FACTS = {"verdict": "not determinable"}


def _written_text(detail: DashboardCodeRunDetailView) -> str:
    """The text the Step wrote, or the empty string when it wrote none."""

    return "" if detail.stdout is None else detail.stdout.text


async def _step_details(
    store_root: Path, context_id: str
) -> list[DashboardCodeRunDetailView]:
    steps = await read_test_context_steps(store_root, ContextId(context_id))
    return [
        await read_test_context_step_detail(
            store_root, ContextId(context_id), step.step_id
        )
        for step in steps
    ]


async def _lane_step_details(
    host: LaneHost, context_id: str
) -> list[DashboardCodeRunDetailView]:
    return await host.loop.run(lambda: _step_details(host.store_root, context_id))


@pytest.mark.asyncio(loop_scope="session")
async def test_a_bare_name_step_writes_nothing_and_a_later_print_and_return_do(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    """The probe's sequence: bind, name the value alone, print it, return it."""

    responses = (
        execute_python_turn("Binding the answer.", f"answer = {_ANSWER!r}"),
        execute_python_turn("Naming the answer.", "answer"),
        execute_python_turn("Printing the answer.", "print(answer)"),
        execute_python_turn("Returning the answer.", "return answer"),
    )
    inference = lane_inference.load(responses)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(host.sdk, "name, print, then return")
    assert inference.request_count == 4

    assert run.output == _ANSWER
    details = await _lane_step_details(host, run.context_id)
    assert [detail.code_run.status for detail in details] == ["succeeded"] * 4
    assert [_written_text(detail) for detail in details] == [
        "",
        "",
        f"{_ANSWER}\n",
        "",
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_a_reached_trailing_variable_is_recorded_without_returning_it(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    inference = lane_inference.load(
        (
            execute_python_turn(
                "Binding a value.", "payload = {'value': 42}\ncalls = []"
            ),
            execute_python_turn("Naming the value.", "calls.append(1)\npayload"),
            execute_python_turn(
                "Returning the value.", "assert calls == [1]\nreturn payload"
            ),
        )
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(host.sdk, "record a discarded variable")
    assert inference.request_count == 3
    assert run.output == {"value": 42}
    snapshot = await host.read(
        read_test_context_state, InternalContextId(run.context_id)
    )
    named_step = snapshot.steps[1]
    assert named_step.terminal_message_id is not None
    report_id = derive_step_report_message_id(named_step.terminal_message_id)
    report = StepReport.model_validate(snapshot.inbox.frame(report_id).payload)
    assert report.discarded_variable == "payload"
    assert report.text_output == ""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed expression and exception probes contain no launch or environment setup.",
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    "code",
    [
        "payload = 42\npayload\nmarker = True",
        "payload = 42\nraise ValueError('stop')\npayload",
        "missing_variable",
        "payload = {'value': 42}\npayload['value']",
        "payload = []\npayload.append(42)",
    ],
)
async def test_other_expressions_and_unreached_variables_add_no_discarded_fact(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    code: str,
) -> None:
    inference = lane_inference.load(
        (
            execute_python_turn("Running an expression probe.", code),
            execute_python_turn("Returning a usable answer.", "return 42"),
        )
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(
            host.sdk, f"inspect-expression-{sha256(code.encode()).hexdigest()}"
        )
    assert inference.request_count == 2
    assert run.output == 42
    snapshot = await host.read(
        read_test_context_state, InternalContextId(run.context_id)
    )
    first_step = snapshot.steps[0]
    assert first_step.terminal_message_id is not None
    report_id = derive_step_report_message_id(first_step.terminal_message_id)
    if snapshot.inbox.has_frame(report_id):
        report = StepReport.model_validate(snapshot.inbox.frame(report_id).payload)
        assert report.discarded_variable is None


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The parametrized programs are fixed namespace-expression and return probes; their opaque parameter represents test source with no environment bootstrap.",
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("named", "code", "output"),
    [
        ("a name", f"answer = {_ANSWER!r}\nanswer\nreturn answer", _ANSWER),
        (
            "a subscript, an attribute and a name",
            f"facts = {_FACTS!r}\nfacts['verdict']\nfacts.keys\nfacts\nreturn facts",
            _FACTS,
        ),
    ],
    ids=["a-name", "a-subscript-an-attribute-and-a-name"],
)
async def test_a_return_after_bare_expressions_in_its_step_is_taken(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    named: str,
    code: str,
    output: object,
) -> None:
    """A bare expression writes nothing, so nothing holds the return after it."""

    inference = lane_inference.load(
        (execute_python_turn("Naming the value and returning it.", code),)
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(host.sdk, f"name {named} then return")
    assert inference.request_count == 1

    assert run.output == output
    details = await _lane_step_details(host, run.context_id)
    assert [detail.code_run.status for detail in details] == ["succeeded"]


pytestmark = pytest.mark.contract_family("runtime.execution")
