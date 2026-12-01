"""Project provider-neutral messages into OpenAI Responses input items."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence

from perdura.abi.json import is_string_object_mapping
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.abi.plugin.provider import (
    LLMMessage,
)

ResponsesMediaRenderer = Callable[[dict[str, object]], list[dict[str, object]] | None]


def project_responses_input(
    messages: Sequence[LLMMessage],
    *,
    media_renderer: ResponsesMediaRenderer | None = None,
) -> tuple[str, list[dict[str, object]]]:
    """Build the Responses ``instructions`` and ``input`` projections.

    ``LLMMessage`` is deliberately provider-neutral. This function is the
    LiteLLM Responses adapter's one wire-projection authority; Chat-shaped
    content is accepted only as an adapter input and never survives into the
    returned Responses items. Earlier reasoning is never replayed.
    """

    system_parts: list[str] = []
    input_items: list[dict[str, object]] = []
    for index, message in enumerate(messages):
        role = message.get("role")
        if not isinstance(role, str):
            raise ValueError(
                f"LiteLLM Responses message[{index}] role must be a string."
            )
        if role == "system":
            system_parts.extend(_system_text_parts(message.get("content"), index=index))
            continue
        if role == "user":
            content = _content_parts(
                message.get("content"),
                target_type="input_text",
                media_renderer=media_renderer,
                location=f"message[{index}] user content",
            )
            if content:
                input_items.append({"role": "user", "content": content})
            continue
        if role == "assistant":
            content = _content_parts(
                message.get("content"),
                target_type="output_text",
                media_renderer=media_renderer,
                location=f"message[{index}] assistant content",
            )
            if content:
                input_items.append({"role": "assistant", "content": content})
            input_items.extend(_function_call_items(message, index=index))
            continue
        if role in {"tool", "function"}:
            input_items.append(
                _function_call_output_item(
                    message,
                    index=index,
                    media_renderer=media_renderer,
                )
            )
            continue
        raise ValueError(
            f"LiteLLM Responses message[{index}] has unsupported role {role!r}."
        )

    return "\n\n".join(system_parts), input_items


def _system_text_parts(content: object, *, index: int) -> list[str]:
    if isinstance(content, str):
        return [content] if content else []
    if not isinstance(content, list):
        raise ValueError(
            f"LiteLLM Responses message[{index}] system content must be text."
        )
    parts: list[str] = []
    for part_index, raw_part in enumerate(content):
        if isinstance(raw_part, str):
            if raw_part:
                parts.append(raw_part)
            continue
        if not is_string_object_mapping(raw_part):
            raise ValueError(
                "LiteLLM Responses system content part must be an object; "
                f"message={index} part={part_index}."
            )
        part_type = raw_part.get("type")
        if part_type not in {
            AgentContentBlockKind.TEXT,
            "input_text",
            "output_text",
        }:
            raise ValueError(
                "LiteLLM Responses system content only supports text parts; "
                f"message={index} part={part_index} type={part_type!r}."
            )
        text = raw_part.get("text")
        if not isinstance(text, str):
            raise ValueError(
                "LiteLLM Responses system text part must contain string text; "
                f"message={index} part={part_index}."
            )
        if text:
            parts.append(text)
    return parts


def _content_parts(
    content: object,
    *,
    target_type: str,
    media_renderer: ResponsesMediaRenderer | None,
    location: str,
) -> list[dict[str, object]]:
    if isinstance(content, str):
        return [{"type": target_type, "text": content}] if content else []
    if not isinstance(content, list):
        raise ValueError(f"{location} must be a string or list of content parts.")

    normalized: list[dict[str, object]] = []
    for index, raw_part in enumerate(content):
        if isinstance(raw_part, str):
            if raw_part:
                normalized.append({"type": target_type, "text": raw_part})
            continue
        if not is_string_object_mapping(raw_part):
            raise ValueError(f"{location}[{index}] must be an object or string.")

        part_type = raw_part.get("type")
        if part_type in {
            AgentContentBlockKind.TEXT,
            "input_text",
            "output_text",
        }:
            text = raw_part.get("text")
            if not isinstance(text, str):
                raise ValueError(f"{location}[{index}] text content must be a string.")
            if text:
                normalized.append({"type": target_type, "text": text})
            continue

        if part_type in {"image_url", "input_image"}:
            normalized.append(
                _input_image_part(raw_part, location=f"{location}[{index}]")
            )
            continue

        if part_type == "file":
            normalized.append(
                _input_file_part(raw_part, location=f"{location}[{index}]")
            )
            continue

        if part_type == AgentContentBlockKind.MEDIA_REF:
            if media_renderer is None:
                raise ValueError(
                    f"{location}[{index}] media_ref has no provider renderer."
                )
            rendered = media_renderer(dict(raw_part))
            if rendered is None:
                raise ValueError(f"{location}[{index}] media_ref is unsupported.")
            normalized.extend(
                _content_parts(
                    rendered,
                    target_type=target_type,
                    media_renderer=None,
                    location=f"{location}[{index}] rendered media",
                )
            )
            continue

        raise ValueError(
            f"{location}[{index}] has unsupported Responses content type {part_type!r}."
        )
    return normalized


def _input_image_part(
    raw_part: Mapping[str, object], *, location: str
) -> dict[str, object]:
    raw_image = raw_part.get("image_url")
    detail: object = raw_part.get("detail")
    if is_string_object_mapping(raw_image):
        url = raw_image.get("url")
        detail = raw_image.get("detail", detail)
    else:
        url = raw_image
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"{location} image content must contain a URL string.")
    image: dict[str, object] = {
        "type": "input_image",
        "image_url": url.strip(),
    }
    if isinstance(detail, str) and detail.strip():
        image["detail"] = detail.strip()
    return image


def _input_file_part(
    raw_part: Mapping[str, object], *, location: str
) -> dict[str, object]:
    """Map litellm's `file` content part to the Responses `input_file` item."""
    raw_file = raw_part.get("file")
    if not is_string_object_mapping(raw_file):
        raise ValueError(f"{location} file content must contain a file object.")
    file_data = raw_file.get("file_data")
    if not isinstance(file_data, str) or not file_data.strip():
        raise ValueError(f"{location} file content must contain file_data.")
    item: dict[str, object] = {"type": "input_file", "file_data": file_data.strip()}
    filename = raw_file.get("filename")
    if isinstance(filename, str) and filename.strip():
        item["filename"] = filename.strip()
    return item


def _function_call_items(message: LLMMessage, *, index: int) -> list[dict[str, object]]:
    raw_tool_calls = message.get("tool_calls")
    if raw_tool_calls is None:
        return []
    if not isinstance(raw_tool_calls, list):
        raise ValueError(
            f"LiteLLM Responses message[{index}] tool_calls must be a list."
        )

    items: list[dict[str, object]] = []
    for call_index, raw_tool_call in enumerate(raw_tool_calls):
        if not is_string_object_mapping(raw_tool_call):
            raise ValueError(
                f"LiteLLM Responses message[{index}] tool_calls[{call_index}] "
                "must be an object."
            )
        function = raw_tool_call.get("function")
        if not is_string_object_mapping(function):
            raise ValueError(
                f"LiteLLM Responses message[{index}] tool_calls[{call_index}] "
                "must contain a function object."
            )
        name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f"LiteLLM Responses message[{index}] tool_calls[{call_index}] "
                "function name must be non-empty."
            )
        call_id = _call_id(raw_tool_call.get("id"))
        if call_id is None:
            call_id = _call_id(raw_tool_call.get("call_id"))
        if call_id is None:
            raise ValueError(
                f"LiteLLM Responses message[{index}] tool_calls[{call_index}] "
                "is missing a call id."
            )
        arguments = function.get("arguments", "{}")
        if is_string_object_mapping(arguments):
            arguments = json.dumps(arguments, ensure_ascii=False)
        elif not isinstance(arguments, str):
            arguments = str(arguments or "{}")
        items.append(
            {
                "type": "function_call",
                "call_id": call_id,
                "name": name.strip(),
                "arguments": arguments.strip() or "{}",
            }
        )
    return items


def _function_call_output_item(
    message: LLMMessage,
    *,
    index: int,
    media_renderer: ResponsesMediaRenderer | None,
) -> dict[str, object]:
    call_id = _call_id(message.get("tool_call_id"))
    if call_id is None:
        call_id = _call_id(message.get("call_id"))
    if call_id is None:
        raise ValueError(
            f"LiteLLM Responses message[{index}] {message.get('role')!r} "
            "message is missing a call id."
        )
    output = message.get("content")
    if isinstance(output, list):
        output = _content_parts(
            output,
            target_type="input_text",
            media_renderer=media_renderer,
            location=f"message[{index}] tool output",
        )
    elif output is None:
        output = ""
    elif not isinstance(output, str):
        output = str(output)
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def _call_id(raw_id: object) -> str | None:
    if not isinstance(raw_id, str):
        return None
    value = raw_id.strip()
    if not value:
        return None
    if "|" in value:
        value = value.split("|", 1)[0].strip()
    if value.startswith("fc_") and len(value) > 3:
        value = f"call_{value[3:]}"
    return value or None


__all__ = ["project_responses_input"]
