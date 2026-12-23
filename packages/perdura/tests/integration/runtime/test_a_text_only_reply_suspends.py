"""A reply that calls no tool ends its inference; an item ceiling is corrected.

An inference is a tool loop: a turn that calls no tool ends it, whatever text
it carries, and runs no code. A reply the provider stopped at its output-item
ceiling is not such a turn: the model is asked once more, without the
provider's optional reasoning items.
"""

from __future__ import annotations

from hashlib import sha256

import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.http_app import read_test_context_steps
from helpers.http_sdk_lane_app import LANE_RESPONSES_MODEL_ID, LaneHost
from helpers.queued_inference import (
    ItemCeilingTurn,
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success


async def _run(
    host: LaneHost, task: str, *, model_id: str = "fake-model"
) -> RunOutcome:
    result = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id=model_id,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(sha256(task.encode()).hexdigest()),
    )
    assert isinstance(result, Success), result
    completed = await wait_for_store_completion(
        host.store_root, ContextId(result.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    return completed.unwrap()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("reply", ["Done. return 55", "```python\nreturn 55\n```"])
async def test_a_reply_without_a_call_ends_the_inference_and_runs_nothing(
    host: LaneHost, lane_inference: QueuedInferenceServer, reply: str
) -> None:
    inference = lane_inference.load((reply,))
    run = await _run(host, "end on a reply " + repr(reply))
    assert run.status is RunOutcomeStatus.RETURNED, run.error
    assert inference.request_count == 1
    assert run.state.code_runs.records == ()


@pytest.mark.asyncio(loop_scope="session")
async def test_a_correction_strips_optional_provider_reasoning(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    inference = lane_inference.load(
        (ItemCeilingTurn(), execute_python_turn("Returning.", return_expression("55")))
    )
    run = await _run(
        host,
        "correct an item ceiling with reasoning",
        model_id=LANE_RESPONSES_MODEL_ID,
    )
    assert run.error is None
    # The ceiling, its correction, and the reply that reads the value.
    assert inference.request_count == 3
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert len(steps) == 1
    payload = inference.received_payloads[1]
    assert isinstance(payload, dict)
    reasoning = [item for item in payload["input"] if item.get("type") == "reasoning"]
    assert reasoning == []
    assert run.output == 55


pytestmark = pytest.mark.contract_family("runtime.execution")
