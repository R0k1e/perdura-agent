"""Agent tests run in turn on one worker lane Host.

Each test on the lane loads its own turns into the lane's one scripted server
and chooses a model by `ContextCreateSpec.model_id`; the lane closes every Context the
test created through the public close and retires its Host when the test did
not end within the turns it loaded.
"""

from __future__ import annotations

import anyio
import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.execution_path import native_execution
from helpers.http_sdk_lane_app import (
    LANE_UNSTREAMED_MODEL_ID,
    LaneHost,
    WorkerHostLane,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    ContextLifecycle,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.execution")

_RETURN_STREAMED = execute_python_turn("Returning.", return_expression("'streamed'"))
_RETURN_UNSTREAMED = execute_python_turn(
    "Returning.", return_expression("'unstreamed'")
)
_NEVER_ASKED = execute_python_turn("Never asked for.", return_expression("'unreached'"))


async def _run(host: LaneHost, task: str, model_id: str) -> RunOutcome:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions=task,
                spec=ContextCreateSpec(
                    model_id=model_id,
                    mcp_servers=(),
                ),
            ),
            idempotency_key=IdempotencyKey(f"worker-lane-run:{task}"),
        )
        assert isinstance(created, Success), created
        result = await wait_for_store_completion(
            host.store_root, ContextId(created.unwrap().context_id)
        )
    assert isinstance(result, Success), result
    return result.unwrap()


async def _lifecycle(host: LaneHost, context_id: str) -> ContextLifecycle:
    result = await host.sdk.workspaces.lifecycle(ContextId(context_id))
    assert isinstance(result, Success), result
    return result.unwrap().lifecycle


def _asked_to_stream(payload: object) -> bool:
    return isinstance(payload, dict) and payload.get("stream") is True


@pytest.mark.asyncio(loop_scope="session")
async def test_agent_tests_share_one_lane_host_until_one_leaves_its_turns(
    worker_host_lane: WorkerHostLane,
) -> None:
    lane = worker_host_lane
    inference = lane.inference

    first = await lane.begin_test()
    try:
        inference.load((_RETURN_STREAMED,))
        streamed = await _run(
            first, "a lane test on the default model", SCRIPTED_MODEL_ID
        )
        assert streamed.status is RunOutcomeStatus.RETURNED, streamed.error
        assert streamed.output == "streamed"
        assert inference.request_count == 1 + int(native_execution())
        assert [_asked_to_stream(p) for p in inference.received_payloads] == [True] * (
            1 + int(native_execution())
        )
    finally:
        await lane.finish_test()

    second = await lane.begin_test()
    try:
        inference.load((_RETURN_UNSTREAMED,))
        unstreamed = await _run(
            second, "a lane test on the unstreamed model", LANE_UNSTREAMED_MODEL_ID
        )
        assert unstreamed.status is RunOutcomeStatus.RETURNED, unstreamed.error
        assert unstreamed.output == "unstreamed"
        assert inference.request_count == 1 + int(native_execution()), (
            "each test counts its own script"
        )
        assert [_asked_to_stream(p) for p in inference.received_payloads] == [False] * (
            1 + int(native_execution())
        )
        # The provider is written before a Host starts, under the exclusive
        # Instance lock; one Host serving both tests is one provider write.
        assert second.app is first.app, "both tests ran on one Host"
        assert await _lifecycle(second, streamed.context_id) is (
            ContextLifecycle.CLOSED
        ), "the first test's Context was closed at its finish"
    finally:
        await lane.finish_test()

    third = await lane.begin_test()
    try:
        assert third.app is first.app
        inference.load((_RETURN_STREAMED, _NEVER_ASKED))
        leaving = await _run(third, "a lane test that leaves a turn", SCRIPTED_MODEL_ID)
        assert leaving.status is RunOutcomeStatus.RETURNED, leaving.error
        assert await _lifecycle(third, unstreamed.context_id) is (
            ContextLifecycle.CLOSED
        ), "the second test's Context was closed at its finish"
    except BaseException:
        lane.mark_tainted("the lane scenario failed before its unserved finish")
        await lane.finish_test()
        raise
    with pytest.raises(RuntimeError):
        await lane.finish_test()

    fourth = await lane.begin_test()
    try:
        assert fourth.app is not first.app, "the Host was retired"
        assert fourth.store_root != first.store_root
        assert inference.unserved_turns == 0, "the next Host starts with no script"
        inference.load((_RETURN_STREAMED,))
        after = await _run(fourth, "a lane test after a retirement", SCRIPTED_MODEL_ID)
        assert after.status is RunOutcomeStatus.RETURNED, after.error
    finally:
        await lane.finish_test()
