"""Unread Messages, their first location, and an answer that reads its question.

A workspace Agent sends a Message, asks a question and sends another Message. The
Dashboard channel list and the workspace directory state the same unread count and
first unread Message; answering the question reads the Message before it and leaves
the one after it unread; marking the last Message seen clears both.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from perdura.abi.json import JsonObject
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.messaging"),
]

_ASK_BETWEEN_TWO_MESSAGES = code_tool_turn(
    "Report, ask, and report again.",
    """await me.dashboard.send("Before the question")
question = me.dashboard.request_confirmation("Accept the new date?", "Answer when ready.")
await question.handle()
await me.dashboard.send("After the question")
answer = await question
{"answered": answer["confirmed"]}""",
)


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path, monkeypatch, (_ASK_BETWEEN_TWO_MESSAGES, "The question was answered.")
    ):
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Ask one question between two reports.",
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
                predicate=lambda snapshot: bool(snapshot.code_runs.running)
                and any(
                    getattr(message.content, "text", None) == "After the question"
                    for message in snapshot.communication.all_messages()
                ),
                what="the running code to mint the question and send both reports",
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
            assert (channel["unread_count"], channel["first_unread_message_id"]) == (
                2,
                before,
            )
            assert entry["unread_count"] == channel["unread_count"]
            assert entry["first_unread"] == {
                "channel_id": channel_id,
                "message_id": before,
            }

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
            assert (channel["unread_count"], channel["first_unread_message_id"]) == (
                1,
                after,
            )
            assert entry["unread_count"] == 1
            assert entry["first_unread"] == {
                "channel_id": channel_id,
                "message_id": after,
            }

            seen = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}/channels/{channel_id}/seen",
                json={"through_message_id": after},
                headers=headers(
                    "answer-reads-earlier-seen", "answer-reads-earlier-seen"
                ),
            )
            assert seen.status_code == 200, seen.text
            channel = await _channel(host, context_id, channel_id)
            entry = await _directory_entry(host, context_id)
            assert (channel["unread_count"], channel["first_unread_message_id"]) == (
                0,
                None,
            )
            assert (entry["unread_count"], entry["first_unread"]) == (0, None)
            finished = await host.on_loop(
                wait_for_context_state,
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                and any(
                    note.text == "The question was answered."
                    for note in snapshot.code_runs.notes
                ),
                what="the same code and its inference to finish after the answer",
            )
            (settled,) = finished.code_runs.settled
            assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
            assert settled.value_excerpt == "{'answered': True}"
