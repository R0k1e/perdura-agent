"""A canonical own reply remains context without becoming a new wake."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.http_app import open_test_http_client, read_test_context_state
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.state import ContextState
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
    PublicContextControlRequest,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.execution")


async def _parked_with_steps(
    instance: Path, context_id: ContextId, steps: int
) -> ContextState:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            snapshot = await read_test_context_state(instance, context_id)
            if (
                len(snapshot.steps) >= steps
                and snapshot.runs[-1].phase is RunPhase.WAITING
            ):
                return snapshot
            await anyio.sleep(0.01)


@pytest.mark.anyio
async def test_a_reply_parks_without_waking_its_sending_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = tmp_path / "instance"
    turns = (
        execute_python_turn("Wait for the user.", "await suspend()"),
        execute_python_turn(
            "Reply once, then wait.",
            "await me.mailbox[me.step][0].reply(text='Paris')\nawait suspend()",
        ),
        execute_python_turn(
            "Answer the follow-up, then wait.",
            "await me.mailbox[me.step][0].reply(text='Still Paris')\nawait suspend()",
        ),
    )
    async with scripted_inference(instance, monkeypatch, turns) as inference:
        async with open_test_http_client(instance) as client:
            started_result = await client.contexts.create(
                ContextCreateRequest(
                    instructions="Answer the next user message once.",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("no-self-wake"),
            )
            assert isinstance(started_result, Success), started_result
            started = started_result.unwrap()
            # This helper reads the same live Host that serves the HTTP client.
            from_host = await read_test_context_state(instance, started.context_id)
            assert len(from_host.steps) <= 1

            # The read helper resolves the registered app without opening
            # a second Host.
            async def parked_after_reply() -> None:
                while True:
                    snapshot = await read_test_context_state(
                        instance, started.context_id
                    )
                    if snapshot.runs and snapshot.runs[-1].phase is RunPhase.WAITING:
                        return
                    await anyio.sleep(0.01)

            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await parked_after_reply()
            sent = await client.channels.send_message(
                ContextId(started.context_id),
                ChannelId(started.channel_id),
                MessageRequest(message="What is the capital of France?"),
                idempotency_key=IdempotencyKey("user-question"),
            )
            assert isinstance(sent, Success), sent
            await _parked_with_steps(instance, started.context_id, 2)
            # A barrier, not a wait: any wake the reply caused was committed
            # with that reply, before this message. Such a wake would run a
            # Step ahead of the follow-up or share the follow-up's Step, so the
            # follow-up's Step being the next one, woken without the reply,
            # shows there was none.
            follow_up = await client.channels.send_message(
                ContextId(started.context_id),
                ChannelId(started.channel_id),
                MessageRequest(message="Are you sure?"),
                idempotency_key=IdempotencyKey("user-follow-up"),
            )
            assert isinstance(follow_up, Success), follow_up
            observed = await _parked_with_steps(instance, started.context_id, 3)
            assert observed.runs[-1].phase is RunPhase.WAITING
            assert inference.request_count == 3
            assert len(observed.steps) == 3
            assert follow_up.unwrap().message_id in {
                str(message_id) for message_id in observed.steps[-1].wake_message_ids
            }
            own_messages = {
                message.message_id
                for message in observed.communication.messages
                if message.origin is not None
                and message.origin.context_id == started.context_id
            }
            assert own_messages
            for step in observed.steps:
                assert set(step.wake_message_ids).isdisjoint(own_messages)
            scheduling = await client.contexts.state(ContextId(started.context_id))
            assert isinstance(scheduling, Success), scheduling
            cancelled = await client.contexts.cancel(
                ContextId(started.context_id),
                PublicContextControlRequest(
                    expected_revision=scheduling.unwrap().control_revision
                ),
                idempotency_key=IdempotencyKey("measurement-finished"),
            )
            assert isinstance(cancelled, Success), cancelled
