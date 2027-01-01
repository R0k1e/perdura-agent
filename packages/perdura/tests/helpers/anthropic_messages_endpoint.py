"""Answer Anthropic Messages requests in process, as the upstream answers them."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

import httpx
import pytest
from perdura.contracts.config.models import ModelEntryPatch

from helpers.queued_inference import SCRIPTED_PROVIDER_API_KEY, ScriptedModel


@dataclass(frozen=True)
class AnthropicModel(ScriptedModel):
    """A model entry on one Anthropic Messages route, named claude-opus-5-5."""

    api_base: str | None = None

    def entry(self, inference_port: int) -> ModelEntryPatch:
        del inference_port
        entry: dict[str, object] = {
            "model_id": self.model_id,
            "protocol": self.protocol,
            "model_name": self.model_name,
        }
        if self.api_base is not None:
            entry["api_base"] = self.api_base
            entry["api_key"] = SCRIPTED_PROVIDER_API_KEY
        return ModelEntryPatch.model_validate(entry)


def messages_reply(
    request: httpx.Request,
    payload: dict[str, object],
    *,
    sequence: int,
    text: str | None = None,
    code: str | None = None,
    tool: str = "code",
) -> httpx.Response:
    """One successful reply: a call of `tool` with `code`, else `text`.

    A request that asks for a stream is answered with the Messages event
    stream; any other with one message document.
    """

    if code is not None:
        block: dict[str, object] = {
            "type": "tool_use",
            "id": f"toolu_{sequence}",
            "name": tool,
            "input": {"code": code},
        }
        stop_reason = "tool_use"
    else:
        block = {"type": "text", "text": text or ""}
        stop_reason = "end_turn"
    usage = {"input_tokens": 12, "output_tokens": 7}
    if not payload.get("stream"):
        return httpx.Response(
            200,
            json={
                "id": f"msg_{sequence}",
                "type": "message",
                "role": "assistant",
                "model": payload.get("model"),
                "content": [block],
                "stop_reason": stop_reason,
                "stop_sequence": None,
                "usage": usage,
            },
            request=request,
        )
    start_block = (
        {**block, "input": {}} if block["type"] == "tool_use" else {**block, "text": ""}
    )
    delta = (
        {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        if block["type"] == "tool_use"
        else {"type": "text_delta", "text": block["text"]}
    )
    events: list[dict[str, object]] = [
        {
            "type": "message_start",
            "message": {
                "id": f"msg_{sequence}",
                "type": "message",
                "role": "assistant",
                "model": payload.get("model"),
                "content": [],
                "stop_reason": None,
                "usage": {"input_tokens": 12, "output_tokens": 0},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": start_block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 7},
        },
        {"type": "message_stop"},
    ]
    body = "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )
    return httpx.Response(
        200,
        text=body,
        headers={"content-type": "text/event-stream"},
        request=request,
    )


def messages_refusal(request: httpx.Request, message: str) -> httpx.Response:
    """Anthropic's HTTP 400 ``invalid_request_error`` with `message`."""

    return httpx.Response(
        400,
        json={
            "type": "error",
            "error": {"type": "invalid_request_error", "message": message},
        },
        request=request,
    )


def route_messages_to(
    answer: Callable[[httpx.Request], httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Answer every Anthropic Messages request in this process with `answer`.

    Every Anthropic Messages route reaches its upstream through an httpx
    client; every other request, including an SDK's own calls to the
    in-process Host, is sent as it would be.
    """

    original_send = httpx.AsyncClient.send

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        if request.url.path.endswith("/v1/messages") and request.method == "POST":
            return answer(request)
        return await original_send(client, request, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx.AsyncClient, "send", send)


__all__ = ["AnthropicModel", "messages_refusal", "messages_reply", "route_messages_to"]
