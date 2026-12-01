from __future__ import annotations

import json
from collections.abc import Sequence

from perdura.abi.json import is_string_object_mapping
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.abi.plugin.provider import (
    LLMMessage,
)
from perdura.plugins.builtin.openai_codex_provider.media_inputs import (
    codex_responses_parts_from_media_ref,
)

_RESPONSE_MESSAGE_STATUSES = {"completed", "incomplete", "in_progress"}


def _explicit_prompt_cache_breakpoint(part: object) -> dict[str, str] | None:
    if not is_string_object_mapping(part):
        return None
    raw_breakpoint = part.get("prompt_cache_breakpoint")
    if raw_breakpoint is None:
        return None
    if not is_string_object_mapping(raw_breakpoint) or raw_breakpoint.get("mode") != (
        "explicit"
    ):
        raise ValueError(
            "Codex Responses input_text prompt_cache_breakpoint must be "
            "{mode: 'explicit'}; "
            f"actual={raw_breakpoint!r}"
        )
    return {"mode": "explicit"}


def _normalize_responses_message_status(
    value: object, *, default: str = "completed"
) -> str:
    if isinstance(value, str):
        status = value.strip().lower().replace("-", "_").replace(" ", "_")
        if status in _RESPONSE_MESSAGE_STATUSES:
            return status
    return default


def _normalize_tool_call_id(raw_id: object) -> str:
    if not isinstance(raw_id, str):
        return ""
    value = raw_id.strip()
    if not value:
        return ""
    if "|" in value:
        call_id = value.split("|", 1)[0].strip()
        return call_id
    if value.startswith("fc_") and len(value) > 3:
        normalized = f"call_{value[3:]}"
        if normalized:
            return normalized
    if value.startswith("call_"):
        return value
    return value


def _split_responses_tool_id(raw_id: object) -> tuple[str | None, str | None]:
    if not isinstance(raw_id, str):
        return None, None
    value = raw_id.strip()
    if not value:
        return None, None
    if "|" in value:
        call_id, response_item_id = value.split("|", 1)
        return call_id.strip() or None, response_item_id.strip() or None
    if value.startswith("fc_") and len(value) > 3:
        return f"call_{value[3:]}", value
    return value, None


def _chat_parts_to_responses_parts(
    content_parts: Sequence[object], *, role: str, model: str = ""
) -> list[dict[str, object]]:
    target_type = "output_text" if role == "assistant" else "input_text"
    normalized: list[dict[str, object]] = []
    for part in content_parts:
        if isinstance(part, str):
            if part:
                normalized.append({"type": target_type, "text": part})
            continue
        if not is_string_object_mapping(part):
            continue

        part_type = part.get("type")
        if part_type in {AgentContentBlockKind.TEXT, "output_text", "input_text"}:
            text = part.get("text", "")
            if text is None:
                text = ""
            if not isinstance(text, str):
                text = str(text)
            breakpoint = _explicit_prompt_cache_breakpoint(part)
            if text or breakpoint is not None:
                normalized_part: dict[str, object] = {
                    "type": target_type,
                    "text": text,
                }
                if breakpoint is not None:
                    normalized_part["prompt_cache_breakpoint"] = breakpoint
                normalized.append(normalized_part)
            continue

        if part_type in {"image_url", "input_image"}:
            source = part.get("image_url")
            if is_string_object_mapping(source):
                url = source.get("url", "")
                detail = source.get("detail")
            else:
                url = source
                detail = part.get("detail")
            if not isinstance(url, str) or not url.strip():
                continue
            image_block: dict[str, object] = {
                "type": "input_image",
                "image_url": url,
            }
            if isinstance(detail, str) and detail.strip():
                image_block["detail"] = detail.strip()
            normalized.append(image_block)
            continue

        if part_type == AgentContentBlockKind.MEDIA_REF and role == "user":
            normalized.extend(
                codex_responses_parts_from_media_ref(
                    dict(part),
                    model=model,
                )
            )
    return normalized


def _normalize_tool_call_output(output: object) -> object:
    if isinstance(output, list):
        normalized_parts: list[dict[str, object]] = []
        for raw_part in output:
            if not is_string_object_mapping(raw_part):
                continue
            raw_type = raw_part.get("type")
            if raw_type == "input_text":
                text = raw_part.get("text")
                if isinstance(text, str) and text:
                    normalized_parts.append({"type": "input_text", "text": text})
                continue
            if raw_type == "input_image":
                image_url = raw_part.get("image_url")
                if isinstance(image_url, str) and image_url:
                    part: dict[str, object] = {
                        "type": "input_image",
                        "image_url": image_url,
                    }
                    detail = raw_part.get("detail")
                    if isinstance(detail, str) and detail.strip():
                        part["detail"] = detail.strip()
                    normalized_parts.append(part)
                continue
            if raw_type == "image_url":
                raw_image = raw_part.get("image_url")
                if is_string_object_mapping(raw_image):
                    url = raw_image.get("url")
                    detail = raw_image.get("detail")
                else:
                    url = raw_image
                    detail = raw_part.get("detail")
                if isinstance(url, str) and url.strip():
                    part: dict[str, object] = {
                        "type": "input_image",
                        "image_url": url,
                    }
                    if isinstance(detail, str) and detail.strip():
                        part["detail"] = detail.strip()
                    normalized_parts.append(part)
                continue
        return normalized_parts if normalized_parts else ""
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    return str(output)


def chat_messages_to_responses_input(
    messages: Sequence[LLMMessage],
    *,
    model: str = "",
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []

    for msg in messages:
        if not is_string_object_mapping(msg):
            continue
        role = msg.get("role")
        if role == "system":
            continue

        if role == "user":
            raw_content = msg.get("content")
            if isinstance(raw_content, list):
                content = _chat_parts_to_responses_parts(
                    raw_content,
                    role="user",
                    model=model,
                )
                if content:
                    items.append({"role": "user", "content": content})
            elif raw_content is not None:
                text = str(raw_content)
                if text.strip():
                    items.append({"role": "user", "content": text})
            continue

        if role == "assistant":
            raw_content = msg.get("content")
            content: list[dict[str, object]] = []
            has_text_content = False
            if isinstance(raw_content, list):
                content = _chat_parts_to_responses_parts(
                    raw_content,
                    role="assistant",
                    model=model,
                )
                has_text_content = any(part.get("text") for part in content)
            elif raw_content is not None:
                text = str(raw_content)
                if text.strip():
                    has_text_content = True
                    content = [{"type": "output_text", "text": text}]

            tool_calls = msg.get("tool_calls")
            if has_text_content and content:
                items.append({"role": "assistant", "content": content})

            if isinstance(tool_calls, list):
                for raw_tool_call in tool_calls:
                    if not is_string_object_mapping(raw_tool_call):
                        continue
                    function_payload = raw_tool_call.get("function")
                    if not is_string_object_mapping(function_payload):
                        continue
                    name = function_payload.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue

                    call_id, response_item_id = _split_responses_tool_id(
                        raw_tool_call.get("id")
                    )
                    if not call_id:
                        call_id = _normalize_tool_call_id(raw_tool_call.get("call_id"))
                    if (
                        not call_id
                        and response_item_id
                        and response_item_id.startswith("fc_")
                    ):
                        mapped = response_item_id[3:]
                        if mapped:
                            call_id = f"call_{mapped}"
                    if not call_id:
                        continue

                    arguments = function_payload.get("arguments")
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
            continue

        if role == "tool":
            call_id, _ = _split_responses_tool_id(msg.get("tool_call_id"))
            if not call_id:
                tool_call_id = msg.get("tool_call_id")
                if not isinstance(tool_call_id, str):
                    continue
                normalized_tool_call_id = tool_call_id.strip()
                if not normalized_tool_call_id:
                    continue
                if (
                    normalized_tool_call_id.startswith("fc_")
                    and len(normalized_tool_call_id) > 3
                ):
                    call_id = f"call_{normalized_tool_call_id[3:]}"
                else:
                    call_id = normalized_tool_call_id
            else:
                call_id = call_id.strip()
            raw_output = msg.get("content")
            # A call result's neutral text and media_ref blocks become the
            # same input parts a user message's would, so its media travels
            # inside the result.
            output = _normalize_tool_call_output(
                _chat_parts_to_responses_parts(raw_output, role="user", model=model)
                if isinstance(raw_output, list)
                else raw_output
            )
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output,
                }
            )
            continue

    return items


def preflight_codex_input_items(raw_items: object) -> list[dict[str, object]]:
    if not isinstance(raw_items, list):
        raise ValueError("Codex Responses input must be a list of input items.")

    normalized: list[dict[str, object]] = []
    seen_reasoning_ids: set[str] = set()

    for idx, item in enumerate(raw_items):
        if not is_string_object_mapping(item):
            raise ValueError(f"Codex Responses input[{idx}] must be an object.")

        item_type = item.get("type")
        role = item.get("role")

        if item_type == "function_call":
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or not call_id.strip():
                raise ValueError(
                    f"Codex Responses input[{idx}] function_call is missing call_id."
                )
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(
                    f"Codex Responses input[{idx}] function_call is missing name."
                )
            arguments = item.get("arguments", "{}")
            if is_string_object_mapping(arguments):
                arguments = json.dumps(arguments, ensure_ascii=False)
            elif not isinstance(arguments, str):
                arguments = str(arguments)
            normalized.append(
                {
                    "type": "function_call",
                    "call_id": _normalize_tool_call_id(call_id),
                    "name": name.strip(),
                    "arguments": arguments.strip() or "{}",
                }
            )
            continue

        if item_type == "function_call_output":
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or not call_id.strip():
                raise ValueError(
                    f"Codex Responses input[{idx}] function_call_output is missing call_id."
                )
            normalized.append(
                {
                    "type": "function_call_output",
                    "call_id": _normalize_tool_call_id(call_id),
                    "output": _normalize_tool_call_output(item.get("output")),
                }
            )
            continue

        if item_type == "reasoning":
            encrypted = item.get("encrypted_content")
            if not isinstance(encrypted, str) or not encrypted.strip():
                raise ValueError(
                    f"Codex Responses input[{idx}] reasoning must have encrypted_content."
                )
            raw_reasoning_id = item.get("id")
            reasoning_id = (
                raw_reasoning_id.strip() if isinstance(raw_reasoning_id, str) else ""
            )
            if reasoning_id and reasoning_id in seen_reasoning_ids:
                continue
            if reasoning_id:
                seen_reasoning_ids.add(reasoning_id)
            normalized_item = {
                "type": "reasoning",
                "encrypted_content": encrypted,
                "summary": item.get("summary", []),
            }
            if not isinstance(normalized_item["summary"], list):
                normalized_item["summary"] = []
            normalized.append(normalized_item)
            continue

        if item_type == "message":
            if role != "assistant":
                raise ValueError(
                    f"Codex Responses input[{idx}] message items must have role='assistant'."
                )
            content = item.get("content")
            if not isinstance(content, list):
                raise ValueError(
                    f"Codex Responses input[{idx}] message item must have content list."
                )
            normalized_content: list[dict[str, object]] = []
            for part_idx, raw_part in enumerate(content):
                if not is_string_object_mapping(raw_part):
                    raise ValueError(
                        f"Codex Responses input[{idx}] message content[{part_idx}] must be an object."
                    )
                part_type = raw_part.get("type")
                if part_type not in {"output_text", "text"}:
                    raise ValueError(
                        f"Codex Responses input[{idx}] message content[{part_idx}] has unsupported type {part_type!r}."
                    )
                text = raw_part.get("text", "")
                if text is None:
                    text = ""
                if not isinstance(text, str):
                    text = str(text)
                normalized_content.append({"type": "output_text", "text": text})
            if not normalized_content:
                raise ValueError(
                    f"Codex Responses input[{idx}] message item must contain at least one text part."
                )
            message_item: dict[str, object] = {
                "type": "message",
                "role": "assistant",
                "status": _normalize_responses_message_status(item.get("status")),
                "content": normalized_content,
            }
            item_id = item.get("id")
            if isinstance(item_id, str) and item_id.strip():
                message_item["id"] = item_id.strip()
            phase = item.get("phase")
            if isinstance(phase, str) and phase.strip():
                message_item["phase"] = phase.strip()
            normalized.append(message_item)
            continue

        if role in {"user", "assistant"}:
            normalized_role = str(role)
            content = item.get("content", "")
            if isinstance(content, list):
                normalized.append(
                    {
                        "role": normalized_role,
                        "content": _chat_parts_to_responses_parts(
                            content,
                            role=normalized_role,
                        ),
                    }
                )
                continue
            text = str(content or "")
            normalized.append({"role": normalized_role, "content": text})
            continue

        raise ValueError(
            f"Codex Responses input[{idx}] has unsupported item shape (type={item_type!r}, role={role!r})."
        )

    return normalized


def preflight_codex_api_kwargs(api_kwargs: object) -> dict[str, object]:
    """Normalize and refuse the JSON body of one Codex Responses request.

    Everything here is a body field. A request header -- the login identity,
    the conversation identity -- is assembled separately and never passes
    through this function, so a header name reaching it is an unsupported
    field rather than something to clean up.
    """

    if not is_string_object_mapping(api_kwargs):
        raise ValueError("Codex Responses request must be a dict.")

    required = {"model", "input"}
    missing = [key for key in required if key not in api_kwargs]
    if missing:
        missing_fields = ", ".join(sorted(missing))
        raise ValueError(
            f"Codex Responses request missing required field(s): {missing_fields}."
        )

    model = api_kwargs.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("Codex Responses request 'model' must be a non-empty string.")
    normalized_input = preflight_codex_input_items(api_kwargs.get("input"))

    tools = api_kwargs.get("tools")
    normalized_tools: list[dict[str, object]] | None = None
    if tools is not None:
        if not isinstance(tools, list):
            raise ValueError(
                "Codex Responses request 'tools' must be a list when provided."
            )
        normalized_tools = []
        for idx, tool in enumerate(tools):
            if not is_string_object_mapping(tool):
                raise ValueError(f"Codex Responses tools[{idx}] must be an object.")
            if tool.get("type") != "function":
                raise ValueError(
                    f"Codex Responses tools[{idx}] has unsupported type {tool.get('type')!r}."
                )
            tool_name = tool.get("name")
            if not isinstance(tool_name, str) or not tool_name.strip():
                raise ValueError(
                    f"Codex Responses tools[{idx}] is missing a valid name."
                )
            normalized_tools.append(
                {
                    "type": "function",
                    "name": tool_name.strip(),
                    "description": str(tool.get("description") or ""),
                    "strict": bool(tool.get("strict", False)),
                    "parameters": tool.get("parameters", {}),
                }
            )

    if "store" in api_kwargs and api_kwargs.get("store") is not False:
        raise ValueError("Codex Responses request 'store' must be false.")

    instructions = api_kwargs.get("instructions")
    instructions_text = instructions.strip() if isinstance(instructions, str) else ""

    normalized: dict[str, object] = {
        "model": model.strip(),
        "input": normalized_input,
        "store": False,
    }
    if instructions_text:
        normalized["instructions"] = instructions_text
    if normalized_tools is not None:
        normalized["tools"] = normalized_tools

    reasoning = api_kwargs.get("reasoning")
    if is_string_object_mapping(reasoning):
        normalized["reasoning"] = reasoning

    include = api_kwargs.get("include")
    if isinstance(include, list):
        normalized["include"] = include

    service_tier = api_kwargs.get("service_tier")
    if isinstance(service_tier, str) and service_tier.strip():
        normalized["service_tier"] = service_tier.strip()

    max_output_tokens = api_kwargs.get("max_output_tokens")
    if isinstance(max_output_tokens, int | float) and max_output_tokens > 0:
        normalized["max_output_tokens"] = int(max_output_tokens)

    temperature = api_kwargs.get("temperature")
    if isinstance(temperature, int | float):
        normalized["temperature"] = float(temperature)

    for passthrough_key in (
        "tool_choice",
        "parallel_tool_calls",
        "prompt_cache_key",
    ):
        passthrough_value = api_kwargs.get(passthrough_key)
        if passthrough_value is not None:
            normalized[passthrough_key] = passthrough_value

    prompt_cache_options = api_kwargs.get("prompt_cache_options")
    if prompt_cache_options is not None:
        if not is_string_object_mapping(prompt_cache_options):
            raise ValueError(
                "Codex Responses request 'prompt_cache_options' must be a dictionary."
            )
        if prompt_cache_options.get("mode") != "explicit":
            raise ValueError(
                "Codex Responses request 'prompt_cache_options.mode' must be "
                "'explicit'."
            )
        if prompt_cache_options.get("ttl") != "30m":
            raise ValueError(
                "Codex Responses request 'prompt_cache_options.ttl' must be '30m'."
            )
        normalized["prompt_cache_options"] = {
            "mode": "explicit",
            "ttl": "30m",
        }

    stream = api_kwargs.get("stream")
    if stream is not None and not isinstance(stream, bool):
        raise ValueError("Codex Responses request 'stream' must be a boolean.")
    # The Codex subscription gateway (chatgpt.com/backend-api/codex/responses)
    # has no non-streaming reply mode: it rejects a request whose "stream"
    # field is absent or false with a 400, so a Codex subscription request
    # always streams. _build_codex_responses_payload is this function's sole
    # caller and always passes stream=True, so the field is forced here too
    # rather than trusted to already be True.
    normalized["stream"] = True

    supported = {
        "model",
        "instructions",
        "input",
        "tools",
        "store",
        "reasoning",
        "include",
        "max_output_tokens",
        "temperature",
        "tool_choice",
        "parallel_tool_calls",
        "prompt_cache_key",
        "prompt_cache_options",
        "service_tier",
        "stream",
    }
    unexpected = sorted(key for key in api_kwargs if key not in supported)
    if unexpected:
        raise ValueError(
            "Codex Responses request has unsupported field(s): "
            f"{', '.join(unexpected)}."
        )

    return normalized


__all__ = [
    "chat_messages_to_responses_input",
    "preflight_codex_api_kwargs",
    "preflight_codex_input_items",
]
