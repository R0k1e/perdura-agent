from __future__ import annotations

import base64
from pathlib import Path

import pytest
from perdura.abi.plugin.media import MediaBoundaryError
from perdura.abi.plugin.provider import ModelReasoningContinuity
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.plugins.builtin.openai_codex_provider.input_protocol import (
    chat_messages_to_responses_input,
    preflight_codex_api_kwargs,
    preflight_codex_input_items,
)
from perdura.primitive.idempotency import IdempotencyKey


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2"),
    [
        pytest.param(
            "call_abc123",
            "call_abc123",
            id="chat_messages_to_responses_input_uses_call_id_for_function_call",
        ),
        pytest.param(
            "call_pair123",
            "call_pair123|fc_pair123",
            id="chat_messages_to_responses_input_accepts_call_pipe_fc_ids",
        ),
        pytest.param(
            "call_abc123",
            "fc_abc123",
            id="chat_messages_to_responses_input_accepts_fc_prefix",
        ),
    ],
)
def test_chat_messages_to_responses_input_uses_call_id_for_function_call(
    case_value_1: str, case_value_2: str
) -> None:
    items = chat_messages_to_responses_input(
        [
            {"role": "user", "content": "Run terminal"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": case_value_2,
                        "type": "function",
                        "function": {"name": "terminal", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": case_value_2, "content": '{"ok":true}'},
        ]
    )
    function_call = next(item for item in items if item.get("type") == "function_call")
    function_output = next(
        item for item in items if item.get("type") == "function_call_output"
    )
    assert function_call["call_id"] == case_value_1
    assert function_output["call_id"] == case_value_1


def test_chat_messages_to_responses_input_omits_prior_reasoning_only() -> None:
    continuity = ModelReasoningContinuity(
        model_id="gpt-5-codex",
        items=[
            {
                "type": "reasoning",
                "id": "rs_001",
                "encrypted_content": "enc_abc",
                "summary": [],
            },
        ],
    )
    items = chat_messages_to_responses_input(
        [
            {"role": "user", "content": "think hard"},
            {
                "role": "assistant",
                "content": "",
                "reasoning_continuity": continuity,
            },
        ],
        model="gpt-5-codex",
    )

    reasoning_indices = [
        i for i, it in enumerate(items) if it.get("type") == "reasoning"
    ]
    assert reasoning_indices == []


def test_chat_messages_to_responses_input_drops_reasoning_continuity_on_model_mismatch() -> (
    None
):
    continuity = ModelReasoningContinuity(
        model_id="gpt-5-codex-previous",
        items=[
            {
                "type": "reasoning",
                "id": "rs_001",
                "encrypted_content": "enc_abc",
                "summary": [],
            },
        ],
    )
    items = chat_messages_to_responses_input(
        [
            {"role": "user", "content": "think hard"},
            {
                "role": "assistant",
                "content": "",
                "reasoning_continuity": continuity,
            },
        ],
        model="gpt-5-codex",
    )

    assert not any(it.get("type") == "reasoning" for it in items)


def test_chat_messages_to_responses_input_strips_reasoning_from_all_assistants() -> (
    None
):
    first_continuity = ModelReasoningContinuity(
        model_id="gpt-5-codex",
        items=[
            {"type": "reasoning", "id": "rs_aaa", "encrypted_content": "enc_1"},
            {"type": "reasoning", "id": "rs_bbb", "encrypted_content": "enc_2"},
        ],
    )
    second_continuity = ModelReasoningContinuity(
        model_id="gpt-5-codex",
        items=[
            {"type": "reasoning", "id": "rs_aaa", "encrypted_content": "enc_1"},
            {"type": "reasoning", "id": "rs_ccc", "encrypted_content": "enc_3"},
        ],
    )
    items = chat_messages_to_responses_input(
        [
            {"role": "user", "content": "think hard"},
            {
                "role": "assistant",
                "content": "",
                "reasoning_continuity": first_continuity,
            },
            {
                "role": "assistant",
                "content": "partial answer",
                "reasoning_continuity": second_continuity,
            },
        ],
        model="gpt-5-codex",
    )

    reasoning_items = [it for it in items if it.get("type") == "reasoning"]
    assert reasoning_items == []


def test_chat_messages_to_responses_input_omits_captured_message_copies() -> None:
    first_continuity = ModelReasoningContinuity(
        model_id="gpt-5-codex",
        items=[
            {
                "type": "message",
                "role": "assistant",
                "status": "in_progress",
                "id": "msg_first",
                "phase": "commentary",
                "content": [{"type": "output_text", "text": "Still working"}],
            },
        ],
    )
    second_continuity = ModelReasoningContinuity(
        model_id="gpt-5-codex",
        items=[
            {
                "type": "message",
                "role": "assistant",
                "status": "in_progress",
                "id": "msg_second",
                "phase": "commentary",
                "content": [{"type": "output_text", "text": "Still working"}],
            },
        ],
    )
    items = chat_messages_to_responses_input(
        [
            {"role": "user", "content": "inspect"},
            {
                "role": "assistant",
                "content": "",
                "reasoning_continuity": first_continuity,
            },
            {
                "role": "assistant",
                "content": "",
                "reasoning_continuity": second_continuity,
            },
        ],
        model="gpt-5-codex",
    )

    message_items = [item for item in items if item.get("type") == "message"]
    assert message_items == []


def test_preflight_codex_input_deduplicates_reasoning_ids() -> None:
    normalized = preflight_codex_input_items(
        [
            {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
            {"type": "reasoning", "id": "rs_xyz", "encrypted_content": "enc_a"},
            {"type": "reasoning", "id": "rs_xyz", "encrypted_content": "enc_a"},
            {"type": "reasoning", "id": "rs_zzz", "encrypted_content": "enc_b"},
            {"role": "assistant", "content": "done"},
        ]
    )

    reasoning_items = [it for it in normalized if it.get("type") == "reasoning"]
    encrypted = [it["encrypted_content"] for it in reasoning_items]
    assert len(reasoning_items) == 2
    assert encrypted.count("enc_a") == 1
    assert "enc_b" in encrypted


def test_preflight_codex_api_kwargs_strips_function_call_id() -> None:
    preflight = preflight_codex_api_kwargs(
        {
            "model": "gpt-5-codex",
            "instructions": "You are Hermes.",
            "input": [
                {"role": "user", "content": "hi"},
                {
                    "type": "function_call",
                    "id": "call_bad",
                    "call_id": "call_good",
                    "name": "terminal",
                    "arguments": "{}",
                },
            ],
            "tools": [],
            "store": False,
        }
    )

    normalized_input = preflight["input"]
    assert isinstance(normalized_input, list)
    fn_call = next(
        item
        for item in normalized_input
        if isinstance(item, dict) and item.get("type") == "function_call"
    )
    assert fn_call["call_id"] == "call_good"


def test_preflight_codex_api_kwargs_rejects_unsupported_function_call_output_without_call_id() -> (
    None
):
    with pytest.raises(ValueError, match="function_call_output is missing call_id"):
        preflight_codex_api_kwargs(
            {
                "model": "gpt-5-codex",
                "instructions": "You are Hermes.",
                "input": [{"type": "function_call_output", "output": "{}"}],
                "tools": [],
                "store": False,
            }
        )


def test_preflight_codex_api_kwargs_rejects_unknown_fields() -> None:
    with pytest.raises(ValueError, match="unsupported field"):
        preflight_codex_api_kwargs(
            {
                "model": "gpt-5-codex",
                "input": [{"role": "user", "content": "hi"}],
                "store": False,
                "unknown": "value",
            }
        )


def test_preflight_codex_input_normalizes_fc_prefix_call_id() -> None:
    normalized = preflight_codex_input_items(
        [
            {
                "type": "function_call",
                "call_id": "fc_abc123",
                "name": "terminal",
                "arguments": "{}",
            }
        ]
    )

    assert normalized[0]["call_id"] == "call_abc123"


def test_chat_messages_to_responses_input_preserves_user_image_parts_as_input_image() -> (
    None
):
    items = chat_messages_to_responses_input(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Inspect this screenshot"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64,AAAA",
                            "detail": "high",
                        },
                    },
                ],
            }
        ]
    )

    assert items == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Inspect this screenshot"},
                {
                    "type": "input_image",
                    "image_url": "data:image/png;base64,AAAA",
                    "detail": "high",
                },
            ],
        }
    ]


def test_chat_messages_to_responses_input_converts_media_ref_png_to_input_image(
    tmp_path: Path,
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nnot-a-real-png-but-provider-bytes"
    image_path = tmp_path / "image.png"
    image_path.write_bytes(png_bytes)
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(png_bytes)
    resource_id = derive_resource_id(IdempotencyKey(f"shown-image:{stored.digest}"))

    items = chat_messages_to_responses_input(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Inspect this upload"},
                    {
                        "type": "media_ref",
                        "path": str(store.resolve_content_path(stored.locator)),
                        "filename": "image.png",
                        "media_type": "image/png",
                        "sha256": str(stored.digest),
                        "source_path": str(image_path),
                        "resource_id": str(resource_id),
                    },
                ],
            }
        ],
        model="gpt-5",
    )

    image_part = items[0]["content"][1]
    assert image_part["type"] == "input_image"
    image_url = str(image_part["image_url"])
    assert image_url.startswith("data:image/png;base64,")
    decoded = base64.b64decode(image_url.split(",", 1)[1])
    assert decoded.startswith(b"\x89PNG\r\n\x1a\n")


def test_chat_messages_to_responses_input_reports_media_boundary_hash_error(
    tmp_path: Path,
) -> None:
    image_path = tmp_path / "image.png"
    png_bytes = b"\x89PNG\r\n\x1a\nactual"
    image_path.write_bytes(png_bytes)
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(png_bytes)
    resource_id = derive_resource_id(IdempotencyKey(f"shown-image:{stored.digest}"))
    resource_path = store.resolve_content_path(stored.locator)

    with pytest.raises(MediaBoundaryError) as exc_info:
        chat_messages_to_responses_input(
            [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "media_ref",
                            "path": str(resource_path),
                            "filename": "image.png",
                            "media_type": "image/png",
                            "sha256": "0" * 64,
                            "source_path": str(image_path),
                            "resource_id": str(resource_id),
                        },
                    ],
                }
            ],
            model="gpt-5",
        )

    diagnostic = exc_info.value.diagnostic
    assert diagnostic.path == str(resource_path)
    assert diagnostic.expected_media_type == "image/png"
    assert diagnostic.plan_kind.value == "direct_image"


def test_preflight_codex_input_normalizes_assistant_image_parts_without_stripping() -> (
    None
):
    normalized = preflight_codex_input_items(
        [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Here is the diagram."},
                    {
                        "type": "image_url",
                        "image_url": {"url": "https://example.test/diagram.png"},
                    },
                ],
            }
        ]
    )

    assert normalized == [
        {
            "role": "assistant",
            "content": [
                {"type": "output_text", "text": "Here is the diagram."},
                {
                    "type": "input_image",
                    "image_url": "https://example.test/diagram.png",
                },
            ],
        }
    ]


def test_preflight_codex_input_preserves_user_input_image_parts() -> None:
    normalized = preflight_codex_input_items(
        [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Inspect this receipt"},
                    {
                        "type": "input_image",
                        "image_url": "data:image/png;base64,AAAA",
                        "detail": "high",
                    },
                ],
            }
        ]
    )

    assert normalized == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Inspect this receipt"},
                {
                    "type": "input_image",
                    "image_url": "data:image/png;base64,AAAA",
                    "detail": "high",
                },
            ],
        }
    ]


def test_a_replayed_call_keeps_its_media_result_without_earlier_reasoning(
    tmp_path: Path,
) -> None:
    """The native call/result pair retains the shown image without reasoning."""

    png_bytes = b"\x89PNG\r\n\x1a\nshown-by-step-2"
    image_path = tmp_path / "shown.png"
    image_path.write_bytes(png_bytes)
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(png_bytes)
    resource_id = derive_resource_id(IdempotencyKey(f"shown-image:{stored.digest}"))
    continuity = ModelReasoningContinuity(
        model_id="gpt-5",
        items=[{"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"}],
    )

    items = chat_messages_to_responses_input(
        [
            {"role": "user", "content": "question"},
            {
                "role": "assistant",
                "content": "",
                "reasoning_continuity": continuity,
                "tool_calls": [
                    {
                        "id": "call-2",
                        "type": "function",
                        "function": {
                            "name": "execute_python",
                            "arguments": '{"code": "show(path)"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-2",
                "content": [
                    {"type": "text", "text": "[Observations] Step=3"},
                    {
                        "type": "media_ref",
                        "path": str(store.resolve_content_path(stored.locator)),
                        "filename": "shown.png",
                        "media_type": "image/png",
                        "sha256": str(stored.digest),
                        "source_path": str(image_path),
                        "resource_id": str(resource_id),
                    },
                ],
            },
        ],
        model="gpt-5",
    )

    assert [item.get("type") or item.get("role") for item in items] == [
        "user",
        "function_call",
        "function_call_output",
    ]
    assert items[2]["call_id"] == "call-2"
    assert items[1]["arguments"] == '{"code": "show(path)"}'
    result = items[2]
    assert result["call_id"] == "call-2"
    output = result["output"]
    assert isinstance(output, list)
    assert output[0] == {"type": "input_text", "text": "[Observations] Step=3"}
    assert output[1]["type"] == "input_image"
    assert str(output[1]["image_url"]).startswith("data:image/png;base64,")
