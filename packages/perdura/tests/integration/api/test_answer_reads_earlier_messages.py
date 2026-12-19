"""Unread Messages, their first location, and an answer that reads its question.

A workspace Agent sends a Message, asks a question and sends another Message. The
Dashboard channel list and the workspace directory state the same unread count and
first unread Message; answering the question reads the Message before it and leaves
the one after it unread; marking the last Message seen clears both.
"""

from __future__ import annotations

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.messaging"),
]

_ASK_BETWEEN_TWO_MESSAGES = execute_python_turn(
    "Report, ask, and report again.",
    """await me.dashboard.send("Before the question")
question = me.dashboard.request_confirmation("Accept the new date?", "Answer when ready.")
await question.handle()
await me.dashboard.send("After the question")
await suspend()""",
)
_FINISH = execute_python_turn("Finish after the answer.", 'return {"answered": True}')


async def _channel(host: LaneHost, context_id: str, channel_id: str) -> JsonObject:
    listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/channels")
    assert listed.status_code == 200, listed.text
    return next(row for row in listed.json() if row["channel_id"] == channel_id)


async def _directory_entry(host: LaneHost, context_id: str) -> JsonObject:
    listed = await host.http.get("/ui-api/v1/workspaces")
    assert listed.status_code == 200, listed.text
    return next(
        row for row in listed.json()["items"] if row["context_id"] == context_id
    )


async def test_answer_reads_the_messages_before_its_request(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_ASK_BETWEEN_TWO_MESSAGES, _FINISH))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="Ask one question between two reports.",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("answer-reads-earlier-run"),
    )
    assert isinstance(created, Success), created
    context_id = str(created.unwrap().context_id)
    channel_id = str(created.unwrap().channel_id)
    await host.on_loop(
        wait_for_context_state,
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: bool(snapshot.runs)
        and snapshot.runs[-1].phase
        in {RunPhase.WAITING, RunPhase.FAILED, RunPhase.SUCCEEDED},
        what="the Context waiting with its question",
    )
    history = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/channels/{channel_id}/messages"
    )
    assert history.status_code == 200, history.text
    rows = history.json()["messages"]
    texts = {
        row["data"].get("text"): row["message_id"]
        for row in rows
        if row["data"].get("kind") == "text"
    }
    before = texts["Before the question"]
    after = texts["After the question"]
    request = next(
        row["message_id"]
        for row in rows
        if row["data"].get("kind") == "interaction_request"
    )

    channel = await _channel(host, context_id, channel_id)
    entry = await _directory_entry(host, context_id)
    assert (channel["unread_count"], channel["first_unread_message_id"]) == (2, before)
    assert entry["unread_count"] == channel["unread_count"]
    assert entry["first_unread"] == {"channel_id": channel_id, "message_id": before}

    answered = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": channel_id,
            "reply_to_message_id": request,
            "response": {"intent": "confirmation", "confirmed": True},
        },
        headers=headers("answer-reads-earlier", "answer-reads-earlier"),
    )
    assert answered.status_code == 200, answered.text

    channel = await _channel(host, context_id, channel_id)
    entry = await _directory_entry(host, context_id)
    assert (channel["unread_count"], channel["first_unread_message_id"]) == (1, after)
    assert entry["unread_count"] == 1
    assert entry["first_unread"] == {"channel_id": channel_id, "message_id": after}

    seen = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}/channels/{channel_id}/seen",
        json={"through_message_id": after},
        headers=headers("answer-reads-earlier-seen", "answer-reads-earlier-seen"),
    )
    assert seen.status_code == 200, seen.text
    channel = await _channel(host, context_id, channel_id)
    entry = await _directory_entry(host, context_id)
    assert (channel["unread_count"], channel["first_unread_message_id"]) == (0, None)
    assert (entry["unread_count"], entry["first_unread"]) == (0, None)
    await host.on_loop(
        wait_for_context_state,
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: snapshot.record.goal_outcome is not None
        or snapshot.runs[-1].phase in {RunPhase.FAILED, RunPhase.CANCELLED},
        what="the Context finishing after the answer",
    )
