from __future__ import annotations

from perdura.infra.runtime.inference.output_processor import (
    parse_available_output_tokens_from_error,
)


def test_parse_anthropic_canonical_format() -> None:
    assert (
        parse_available_output_tokens_from_error(
            "max_tokens: 32768 > context_window: 200000 - input_tokens: 190000 = available_tokens: 10000"
        )
        == 10000
    )


def test_parse_variant_spacing() -> None:
    assert (
        parse_available_output_tokens_from_error(
            "max_tokens: 32768 > 200000 available_tokens : 5000"
        )
        == 5000
    )


def test_parse_natural_language_hint() -> None:
    assert (
        parse_available_output_tokens_from_error(
            "max_tokens must be at most 10000 given your prompt (available tokens: 10000)"
        )
        == 10000
    )


def test_parse_single_available_token() -> None:
    assert (
        parse_available_output_tokens_from_error(
            "max_tokens: 9999 > context_window: 10000 - input_tokens: 9999 = available_tokens: 1"
        )
        == 1
    )


def test_prompt_too_long_is_not_output_cap() -> None:
    assert (
        parse_available_output_tokens_from_error(
            "prompt is too long: 205000 tokens > 200000 maximum"
        )
        is None
    )


def test_context_length_exceeded_is_not_output_cap() -> None:
    assert (
        parse_available_output_tokens_from_error(
            "context_length_exceeded: prompt has 131073 tokens, limit is 131072"
        )
        is None
    )


def test_generic_context_window_exceeded_is_not_output_cap() -> None:
    assert (
        parse_available_output_tokens_from_error(
            "context window exceeded: maximum is 32768 tokens"
        )
        is None
    )


def test_empty_error_has_no_tokens() -> None:
    assert parse_available_output_tokens_from_error("") is None
