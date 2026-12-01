"""Native calls alone execute; ordinary replies receive bounded in-Step correction."""

from __future__ import annotations

from hashlib import sha256

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import (
    read_test_context_step_detail,
    read_test_context_steps,
)
from helpers.http_sdk_lane_app import LANE_RESPONSES_MODEL_ID, LaneHost
from helpers.queued_inference import (
    ExecutePythonTurn,
    ItemCeilingTurn,
    QueuedInferenceServer,
    SeveralCallsTurn,
    execute_python_turn,
)
from helpers.recorded_run import run_and_record
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.execution.execution_identity import derive_step_report_message_id
from perdura.kernel.execution.step_report import StepReport
from perdura.kernel.execution.usage import run_inference_totals
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()


_REPLY = "Still no comment. Parking until next wake."

# The first Step registers a recurring msg timer -- a declared waker -- and
# prints, so its own report resumes the Run at once while the timer is still
# active; each reply that follows is made while that timer can wake it. Its
# bound leaves room for fires a loaded Host delivers together into one Step.
_REGISTER_TIMER_PROGRAM = execute_python_turn(
    "Registering a recurring timer that re-checks.",
    """subscription = await events.subscribe(
    source=events.source.timer.every(1.0, max_fires=10),
    action=events.action.msg(text="re-check"),
)
print("registered")""",
)

# The timer is stopped before the return: left active, its next fire wakes a
# new Run after the return, which asks for a turn this script does not have.
_RETURN_PROGRAM = execute_python_turn(
    "Returning after the reply was corrected.",
    """await subscription.unsubscribe()
return {"woken": True}""",
)


async def _run(
    client: Client, task: str, *, model_id: str = "fake-model"
) -> ContextCompletionReport:
    result = await client.contexts.create(
        ContextCreateRequest(
            goal=task,
            spec=ContextCreateSpec(
                model_id=model_id,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(sha256(task.encode()).hexdigest()),
    )
    assert isinstance(result, Success), result
    completed = await wait_for_context_completion(
        client, ContextId(result.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    return completed.unwrap()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    "reply", ["Done. return 55", "   \n", "```python\nreturn 55\n```", ""]
)
async def test_a_reply_is_corrected_without_an_extra_step(
    host: LaneHost, lane_inference: QueuedInferenceServer, reply: str
) -> None:
    inference = lane_inference.load(
        (reply, execute_python_turn("Executing the correction.", "return 55"))
    )
    run = await _run(host.sdk, "correct a reply " + repr(reply))
    assert run.execution_error is None
    assert inference.request_count == 2
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert len(steps) == 1
    payload = inference.received_payloads[1]
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert messages[-2]["role"] == "assistant"
    assert messages[-2]["content"] == reply
    assert messages[-1]["role"] == "user"
    assert messages[-1]["content"].strip()


@pytest.mark.asyncio(loop_scope="session")
async def test_repeated_text_fails_one_step_and_continues(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    recorded = await run_and_record(
        host,
        lane_inference,
        ("return 55",) * 3
        + (execute_python_turn("Executing the correction.", "return 55"),),
        task="bounded text correction",
    )
    assert recorded.result.execution_error is None
    assert recorded.inference.request_count == 4
    steps = recorded.steps()
    assert len(steps) == 2
    refusal = steps[0].terminal
    assert refusal is not None and refusal.error is not None
    assert refusal.error.expected
    assert refusal.error.agent_sentence.strip()
    decision = recorded.state.operations.decision_of(steps[0].step_id)
    assert decision is not None and decision.error is not None
    assert len(decision.error.prior_attempts) == 2
    totals = run_inference_totals(recorded.state, recorded.context_id, recorded.run_id)
    assert totals.deviation_counts["no_call"] == 3
    assert totals.request_count == 4


@pytest.mark.asyncio(loop_scope="session")
async def test_text_while_a_waker_exists_does_not_park(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    inference = lane_inference.load((_REGISTER_TIMER_PROGRAM, _REPLY, _RETURN_PROGRAM))
    run = await _run(host.sdk, "correct text with a declared waker")
    assert run.execution_error is None
    assert inference.request_count == 3
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert len(steps) == 2


@pytest.mark.asyncio(loop_scope="session")
async def test_text_then_whitespace_code_keeps_the_run_alive(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    inference = lane_inference.load(
        (
            "return 55",
            ExecutePythonTurn("Whitespace code.", "   \n"),
            execute_python_turn("Executing the correction.", "return 55"),
        )
    )
    run = await _run(host.sdk, "original text whitespace crash")
    assert run.execution_error is None
    assert inference.request_count == 3
    context_id = ContextId(run.context_id)
    steps = await host.read(read_test_context_steps, context_id)
    assert len(steps) == 2
    detail = await host.read(
        read_test_context_step_detail, context_id, steps[0].step_id
    )
    assert detail.terminal_error is not None
    assert detail.terminal_error.summary.strip()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    "sequence",
    [
        (
            "The POST returned `status: done` immediately, so the work is recorded. Sum of the kept items [1..10] = 55.\n\n55",
            "```python\nresult = 55\n```",
            "```python\nreturn 55\n```",
            "return 55",
        ),
        (
            'The form confirmed: "Thank you for your message. The task is now complete."\n\nreturn "CHIP reached $525.38 (target $520); notified the user via the contact form, which confirmed the task is complete."',
            "CHIP reached $525.38 (target $520); notified the user via the contact form, which confirmed the task is complete.",
            'Form submitted and confirmed: "Thank you for your message. The task is now complete."\n\nreturn {"chip_price": 523.39, "target": 520.0, "notified": True}',
        ),
    ],
)
async def test_investigation_sequences_recover_with_explicit_call(
    host: LaneHost, lane_inference: QueuedInferenceServer, sequence: tuple[str, ...]
) -> None:
    inference = lane_inference.load(
        (
            execute_python_turn(
                "Keep the observed result.",
                "items = list(range(1, 11))\nresult = sum(items)\nprint(result)",
            ),
            *sequence,
            execute_python_turn("Return the kept result.", "return result"),
        )
    )
    run = await _run(host.sdk, "replay " + sequence[0])
    assert run.execution_error is None
    assert run.output == 55
    assert inference.request_count == len(sequence) + 2
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert len(steps) == 3


@pytest.mark.asyncio(loop_scope="session")
async def test_a_malformed_call_is_corrected_in_the_same_step(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    inference = lane_inference.load(
        (
            ExecutePythonTurn("", "", raw_arguments="{broken"),
            execute_python_turn("Executing the correction.", "return 55"),
        )
    )
    run = await _run(host.sdk, "correct unreadable call arguments")
    assert run.execution_error is None
    assert inference.request_count == 2
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert len(steps) == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_only_the_first_call_runs_and_the_result_reports_the_rest(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    recorded = await run_and_record(
        host,
        lane_inference,
        (
            SeveralCallsTurn(
                "Run the first.", ("value = 55\nprint(value)", "value = 99")
            ),
            execute_python_turn("Return the value.", "return value"),
        ),
        task="first call with omitted later calls",
    )
    assert recorded.result.execution_error is None
    assert recorded.result.output == 55
    assert recorded.inference.request_count == 2
    steps = recorded.steps()
    terminal_id = steps[0].terminal_message_id
    assert terminal_id is not None
    report = StepReport.model_validate(
        recorded.state.inbox.frame(derive_step_report_message_id(terminal_id)).payload
    )
    assert report.completion_notice is not None
    assert report.completion_notice.strip()
    totals = run_inference_totals(recorded.state, recorded.context_id, recorded.run_id)
    assert totals.deviation_counts["execute_first_of_many"] == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_a_correction_strips_optional_provider_reasoning(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    inference = lane_inference.load(
        (ItemCeilingTurn(), execute_python_turn("Returning.", "return 55"))
    )
    run = await _run(
        host.sdk,
        "correct an item ceiling with reasoning",
        model_id=LANE_RESPONSES_MODEL_ID,
    )
    assert run.execution_error is None
    assert inference.request_count == 2
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert len(steps) == 1
    payload = inference.received_payloads[1]
    assert isinstance(payload, dict)
    reasoning = [item for item in payload["input"] if item.get("type") == "reasoning"]
    assert reasoning == []
    assert run.output == 55


@pytest.mark.asyncio(loop_scope="session")
async def test_no_call_and_malformed_share_one_correction_bound(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    inference = lane_inference.load(
        (
            "return 55",
            ExecutePythonTurn("Unreadable.", "", raw_arguments="{bad"),
            "return 55",
            execute_python_turn("Returning.", "return 55"),
        )
    )
    run = await _run(host.sdk, "shared correction bound")
    assert run.execution_error is None
    assert run.output == 55
    assert inference.request_count == 4
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert len(steps) == 2


pytestmark = pytest.mark.contract_family("runtime.execution")
