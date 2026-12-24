"""Project the Agent's messages into Codex Responses input items."""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.json import is_string_object_mapping
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.abi.plugin.provider import LLMMessage
from perdura.plugins.builtin.openai_codex_provider.media_inputs import (
    codex_responses_parts_from_media_ref,
)
from perdura.plugins.provider_inference import (
    responses_call_id,
    responses_function_call,
)


def _responses_parts(
    content_parts: Sequence[object], *, role: str, model: str
) -> list[dict[str, object]]:
    text_type = "output_text" if role == "assistant" else "input_text"
    normalized: list[dict[str, object]] = []
    for part in content_parts:
        if isinstance(part, str):
            if part:
                normalized.append({"type": text_type, "text": part})
            continue
        if not is_string_object_mapping(part):
            continue
        part_type = part.get("type")
        if part_type in {AgentContentBlockKind.TEXT, "output_text", "input_text"}:
            raw_text = part.get("text")
            text = "" if raw_text is None else str(raw_text)
            if text:
                normalized.append({"type": text_type, "text": text})
        elif part_type in {"image_url", "input_image"}:
            source = part.get("image_url")
            image = source if is_string_object_mapping(source) else part
            url = image.get("url") if image is source else source
            detail = image.get("detail")
            if not isinstance(url, str) or not url.strip():
                continue
            block: dict[str, object] = {"type": "input_image", "image_url": url}
            if isinstance(detail, str) and detail.strip():
                block["detail"] = detail.strip()
            normalized.append(block)
        elif part_type == AgentContentBlockKind.MEDIA_REF and role == "user":
            normalized.extend(
                codex_responses_parts_from_media_ref(dict(part), model=model)
            )
    return normalized


def _message_item(
    content: object, *, role: str, model: str
) -> dict[str, object] | None:
    """One user or assistant message, or None when it carries nothing to send."""
    if isinstance(content, list):
        parts = _responses_parts(content, role=role, model=model)
        # An assistant message without text is only its calls.
        carried = parts if role == "user" else [p for p in parts if p.get("text")]
        return {"role": role, "content": parts} if carried else None
    text = "" if content is None else str(content)
    if not text.strip():
        return None
    if role == "user":
        return {"role": role, "content": text}
    return {"role": role, "content": [{"type": "output_text", "text": text}]}


def _function_call_items(raw_calls: object) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for raw_call in raw_calls if isinstance(raw_calls, list) else ():
        if not is_string_object_mapping(raw_call):
            continue
        function = raw_call.get("function")
        if not is_string_object_mapping(function):
            continue
        name = function.get("name")
        call_id = responses_call_id(raw_call.get("id")) or responses_call_id(
            raw_call.get("call_id")
        )
        if isinstance(name, str) and name.strip() and call_id:
            items.append(
                responses_function_call(call_id, name, function.get("arguments"))
            )
    return items


def chat_messages_to_responses_input(
    messages: Sequence[LLMMessage], *, model: str = ""
) -> list[dict[str, object]]:
    """The ``input`` items of a Codex request; earlier reasoning is not replayed."""
    items: list[dict[str, object]] = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role in {"user", "assistant"}:
            item = _message_item(content, role=role, model=model)
            if item is not None:
                items.append(item)
            if role == "assistant":
                items.extend(_function_call_items(message.get("tool_calls")))
        elif role == "tool":
            raw_id = message.get("tool_call_id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            # A call result's neutral text and media_ref blocks become the
            # same input parts a user message's would, so its media travels
            # inside the result.
            output = (
                _responses_parts(content, role="user", model=model) or ""
                if isinstance(content, list)
                else ""
                if content is None
                else str(content)
            )
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": responses_call_id(raw_id),
                    "output": output,
                }
            )
    return items


__all__ = ["chat_messages_to_responses_input"]
