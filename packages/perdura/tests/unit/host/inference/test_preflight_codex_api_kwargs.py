from __future__ import annotations

import pytest
from perdura.plugins.builtin.openai_codex_provider.input_protocol import (
    preflight_codex_api_kwargs,
)


def _base_request_kwargs() -> dict[str, object]:
    return {
        "model": "gpt-5-codex",
        "instructions": "You are Hermes.",
        "input": [{"role": "user", "content": "hi"}],
        "tools": [],
        "store": False,
    }


def test_preflight_codex_api_kwargs_allows_reasoning_and_include_temperature() -> None:
    kwargs = _base_request_kwargs()
    kwargs["reasoning"] = {"effort": "high"}
    kwargs["include"] = ["reasoning.encrypted_content"]
    kwargs["temperature"] = 0.7
    kwargs["tool_choice"] = "auto"
    kwargs["parallel_tool_calls"] = True
    kwargs["service_tier"] = "priority"
    kwargs["max_output_tokens"] = 4096

    normalized = preflight_codex_api_kwargs(kwargs)

    assert normalized["reasoning"] == {"effort": "high"}
    assert normalized["include"] == ["reasoning.encrypted_content"]
    assert normalized["temperature"] == 0.7
    assert normalized["tool_choice"] == "auto"
    assert normalized["parallel_tool_calls"] is True
    assert normalized["service_tier"] == "priority"
    assert normalized["max_output_tokens"] == 4096


def test_preflight_codex_api_kwargs_always_forces_stream_true() -> None:
    """A Codex subscription request always streams: the Codex subscription
    gateway has no non-streaming reply mode, so the normalized payload always
    carries a literal `stream: true`, whether the input explicitly requests
    it or omits the field entirely."""
    kwargs = _base_request_kwargs()
    kwargs["stream"] = True

    normalized = preflight_codex_api_kwargs(kwargs)

    assert normalized["stream"] is True

    kwargs_without_stream = _base_request_kwargs()

    normalized_without_stream = preflight_codex_api_kwargs(kwargs_without_stream)

    assert normalized_without_stream["stream"] is True


def test_preflight_codex_api_kwargs_rejects_invalid_stream_type() -> None:
    kwargs = _base_request_kwargs()
    kwargs["stream"] = "yes"

    with pytest.raises(ValueError, match="stream' must be a boolean"):
        preflight_codex_api_kwargs(kwargs)


def test_preflight_codex_api_kwargs_refuses_a_header_in_the_body() -> None:
    """SESSION-007: this preflight validates the JSON body, and a header is not
    one of its fields. `extra_headers` is refused as an unsupported field
    rather than quietly normalized into the body."""

    kwargs = _base_request_kwargs()
    kwargs["extra_headers"] = {"session_id": "perdura:v1:conversation"}

    with pytest.raises(ValueError, match="unsupported field"):
        preflight_codex_api_kwargs(kwargs)


def test_preflight_codex_api_kwargs_defaults_store_to_false_when_omitted() -> None:
    kwargs = _base_request_kwargs()
    del kwargs["store"]

    normalized = preflight_codex_api_kwargs(kwargs)

    assert normalized["store"] is False


def test_preflight_codex_api_kwargs_rejects_store_true() -> None:
    kwargs = _base_request_kwargs()
    kwargs["store"] = True

    with pytest.raises(ValueError, match="'store' must be false"):
        preflight_codex_api_kwargs(kwargs)


def test_preflight_codex_api_kwargs_uses_strict_tool_name_normalization() -> None:
    kwargs = _base_request_kwargs()
    kwargs["tools"] = [
        {
            "type": "function",
            "name": "terminal",
            "description": "Run command",
            "strict": "true",
            "parameters": {"type": "object", "properties": {}},
        }
    ]

    normalized = preflight_codex_api_kwargs(kwargs)
    tool = normalized["tools"][0]

    assert isinstance(tool["strict"], bool)
    assert tool["strict"] is True
    assert tool["name"] == "terminal"
