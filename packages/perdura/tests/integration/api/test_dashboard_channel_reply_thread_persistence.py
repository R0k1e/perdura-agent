"""Native Context channel reply threads retain their public projection."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_store_completion
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ChannelId, ContextId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec
from perdura.sdk import ContextId as RemoteContextId
from returns.result import Success

pytestmark = pytest.mark.anyio

_ROOT_MESSAGE_TEXT = "Root Message that carries the Context channel reply thread."
_REPLY_MESSAGE_TEXT = "One reply, so the root Message reports a reply summary."
_OPEN_RUN = execute_python_turn(
    "Open a Context so its operator channel can accept messages.",
    return_expression('{"opened": True}'),
)
# The two posted Messages wake the Context's conversation once a Host has its
# owners resident; the turn ends it without writing into the reply thread.
_CONVERSATION_RUN = execute_python_turn(
    "Acknowledge the posted Messages without replying.",
    return_expression('{"acknowledged": True}'),
)


async def _send_message(
    raw: httpx.AsyncClient,
    *,
    context_id: ContextId,
    channel_id: ChannelId,
    text: str,
    key: str,
    reply_to_message_id: str | None,
) -> str:
    response = await raw.post(
        f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages",
        json={"message": text, "reply_to_message_id": reply_to_message_id},
        headers={"X-Request-ID": f"{key}-request", "Idempotency-Key": key},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["message_id"])


@pytest.mark.anyio
async def test_context_channel_reply_thread_and_summary_survive_host_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "context-reply-thread-instance"
    async with scripted_inference(
        store_root, monkeypatch, (_OPEN_RUN, _CONVERSATION_RUN)
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with (
                Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as sdk,
                httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as raw,
            ):
                started = await sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Open a Context channel for a reply thread.",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("context-reply-thread-run"),
                )
                assert isinstance(started, Success), started
                context_id = ContextId(started.unwrap().context_id)
                completed = await wait_for_store_completion(
                    store_root, RemoteContextId(str(context_id))
                )
                assert isinstance(completed, Success), completed
                channel_id = ChannelId(str(operator_channel_id(context_id)))

                root_message_id = await _send_message(
                    raw,
                    context_id=context_id,
                    channel_id=channel_id,
                    text=_ROOT_MESSAGE_TEXT,
                    key="context-reply-thread-root",
                    reply_to_message_id=None,
                )
                reply_message_id = await _send_message(
                    raw,
                    context_id=context_id,
                    channel_id=channel_id,
                    text=_REPLY_MESSAGE_TEXT,
                    key="context-reply-thread-reply",
                    reply_to_message_id=root_message_id,
                )

                messages_response = await raw.get(
                    f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages"
                )
                assert messages_response.status_code == 200, messages_response.text
                messages = messages_response.json()["messages"]
                root = next(
                    item for item in messages if item["message_id"] == root_message_id
                )
                reply = next(
                    item for item in messages if item["message_id"] == reply_message_id
                )
                assert root["meta"]["reply_summary"]["reply_count"] == 1
                history = await raw.get(
                    f"/ui-api/v1/contexts/{context_id}/history/messages",
                    params={"limit": 200},
                )
                assert history.status_code == 200, history.text
                said = {
                    record["message_id"]: record["named"]["stored"]["content"]["text"]
                    for record in history.json()["records"]
                    if record["message_name"] == MESSAGE_POSTED
                }
                assert said[root_message_id] == _ROOT_MESSAGE_TEXT
                assert said[reply_message_id] == _REPLY_MESSAGE_TEXT
                assert root["meta"]["sender_identity"]["is_operator"] is True
                assert reply["meta"]["reply_parent"]["message_id"] == root_message_id
                assert (
                    reply["meta"]["reply_parent"]["sender_identity"]
                    == root["meta"]["sender_identity"]
                )

                thread_response = await raw.get(
                    f"/api/v1/contexts/{context_id}/channels/{channel_id}/reply-thread",
                    params={"anchor": root_message_id},
                )
                assert thread_response.status_code == 200, thread_response.text
                thread = thread_response.json()
                assert thread["root"]["message_id"] == root_message_id
                assert [item["message_id"] for item in thread["replies"]] == [
                    reply_message_id
                ]

        reopened = create_test_http_app(store_root)
        async with reopened.router.lifespan_context(reopened):
            transport = httpx.ASGITransport(app=reopened)
            async with httpx.AsyncClient(
                base_url="http://perdura.test",
                transport=transport,
                headers={"Authorization": f"Bearer {http_app_token(reopened)}"},
            ) as raw:
                persisted = await raw.get(
                    f"/api/v1/contexts/{context_id}/channels/{channel_id}/reply-thread",
                    params={"anchor": root_message_id},
                )
                await inference.await_script_consumed()

    assert persisted.status_code == 200, persisted.text
    persisted_thread = persisted.json()
    assert persisted_thread["root"]["message_id"] == root_message_id
    assert [item["message_id"] for item in persisted_thread["replies"]] == [
        reply_message_id
    ]
