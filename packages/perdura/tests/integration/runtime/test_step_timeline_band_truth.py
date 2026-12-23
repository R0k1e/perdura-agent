"""CodeRun timeline spans follow one another across one Context's wakes."""

from __future__ import annotations

from itertools import pairwise
from pathlib import Path

import pytest
from helpers.context_completion import run_outcome
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import CodeRunRecord
from perdura.kernel.context.inference_reading import inference_read_facts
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

_STEP_ONE = code_tool_turn("Record the first observation.", "value = 'one'")
_STEP_TWO = code_tool_turn("Record the second observation.", "value = 'two'")
_STEP_THREE = code_tool_turn("Read the Context value.", "value")
_IDLE = "Ready for another request."

_ROUNDING_TOLERANCE_SECONDS = 0.002


def _recorded_overlaps(
    records: tuple[CodeRunRecord, ...],
) -> tuple[tuple[int, int], ...]:
    return tuple(
        (earlier.seq, later.seq)
        for earlier, later in pairwise(records)
        if earlier.settled_at is not None
        and earlier.settled_at > later.submitted_at + _ROUNDING_TOLERANCE_SECONDS
    )


@pytest.mark.anyio
async def test_a_step_timeline_band_tracks_measured_compute_for_one_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path, monkeypatch, (_STEP_ONE, _IDLE, _STEP_TWO, _IDLE, _STEP_THREE, _IDLE)
    ):
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="record three sequential CodeRuns",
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
                predicate=lambda current: bool(inference_read_facts(current))
                and len(current.code_runs.notes) == 1
                and len(current.code_runs.settled) == 1,
                what="first code and inference to settle",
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
                predicate=lambda current: len(current.code_runs.notes) == 2
                and len(current.code_runs.settled) == 2,
                what="second code and inference to settle",
            )
            second_wake = await host.sdk.channels.send_message(
                PublicContextId(str(context_id)),
                ChannelId(created.channel_id),
                MessageRequest(message="return the Context result"),
                idempotency_key=IdempotencyKey("message:timeline-third"),
            )
            assert isinstance(second_wake, Success), second_wake
            completed = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda current: len(current.code_runs.notes) == 3,
                what="the third inference to conclude",
            )
            report = run_outcome(completed)
            assert report.status.value == "returned", report
            assert report.output == "two"
            assert report.error is None

            records = completed.code_runs.records

            assert len(records) == 3
            assert all(record.settled_at is not None for record in records)
            assert len({record.inference_id for record in records}) == 3
            assert _recorded_overlaps(records) == ()


pytestmark = pytest.mark.contract_family("runtime.execution")
