"""Step Timeline spans follow one another across one Context's wakes."""

from __future__ import annotations

from itertools import pairwise

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.recorded_step import RecordedStep
from perdura.abi.execution.run_phase import RunPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk import ContextId as PublicContextId
from returns.result import Success

_STEP_ONE = execute_python_turn(
    "Recording the first observation, then parking.",
    "value = 'one'\nawait suspend()",
)
_STEP_TWO = execute_python_turn(
    "Recording the second observation, then parking.",
    "value = 'two'\nawait suspend()",
)
_STEP_THREE = execute_python_turn("Returning the Context result.", "return value")

_ROUNDING_TOLERANCE_SECONDS = 0.002


def _recorded_overlaps(
    steps: tuple[RecordedStep, ...],
) -> tuple[tuple[int, int], ...]:
    return tuple(
        (earlier.step_seq, later.step_seq)
        for earlier, later in pairwise(steps)
        if earlier.code_run.settled_at is not None
        and earlier.code_run.settled_at
        > later.code_run.submitted_at + _ROUNDING_TOLERANCE_SECONDS
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_a_step_timeline_band_tracks_measured_compute_for_one_context(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_STEP_ONE, _STEP_TWO, _STEP_THREE))
    state = host_server_state(host.app)
    result = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="record three sequential Steps",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=[],
            ),
        ),
        idempotency_key=IdempotencyKey("context:step-timeline-band-truth"),
    )
    assert isinstance(result, Success), result
    created = result.unwrap()
    context_id = ContextId(created.context_id)
    await host.on_loop(
        wait_for_context_state,
        state,
        context_id=context_id,
        predicate=lambda current: bool(current.runs)
        and current.runs[-1].phase is RunPhase.WAITING
        and len(current.steps) == 1,
        what="Step 1 to settle and park",
    )
    first_wake = await host.sdk.channels.send_message(
        PublicContextId(str(context_id)),
        ChannelId(created.channel_id),
        MessageRequest(message="record the second observation"),
        idempotency_key=IdempotencyKey("message:timeline-second"),
    )
    assert isinstance(first_wake, Success), first_wake
    await host.on_loop(
        wait_for_context_state,
        state,
        context_id=context_id,
        predicate=lambda current: current.runs[-1].phase is RunPhase.WAITING
        and len(current.steps) == 2,
        what="Step 2 to settle and park",
    )
    second_wake = await host.sdk.channels.send_message(
        PublicContextId(str(context_id)),
        ChannelId(created.channel_id),
        MessageRequest(message="return the Context result"),
        idempotency_key=IdempotencyKey("message:timeline-third"),
    )
    assert isinstance(second_wake, Success), second_wake
    completed = await wait_for_context_completion(
        host.sdk, PublicContextId(str(context_id))
    )
    assert isinstance(completed, Success), completed
    report = completed.unwrap()
    assert report.status.value == "returned", report
    assert report.output == "two"
    assert report.error is None

    steps = tuple(await host.read(read_test_context_steps, context_id))

    assert len(steps) == 3
    assert len({step.run_id for step in steps}) == 3
    assert _recorded_overlaps(steps) == ()


pytestmark = pytest.mark.contract_family("runtime.execution")
