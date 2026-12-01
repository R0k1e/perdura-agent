from __future__ import annotations

from perdura.abi.plugin.provider import (
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    UsageMetrics,
)
from perdura.infra.runtime.inference.output_processor import (
    FailureKind,
    InferenceDecisionStatus,
    OutputProcessor,
)


def test_output_processor_marks_reasoning_only_as_incomplete() -> None:
    processor = OutputProcessor()

    decision = processor.assess_success(
        content="",
        usage=UsageMetrics(),
        finish_reason="stop",
        response_items=[
            {
                "type": "reasoning",
                "id": "rs_001",
                "summary": [],
                "encrypted_content": "enc_abc",
            }
        ],
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.finish_reason == "incomplete"
    assert decision.content == ""


def test_output_processor_marks_reasoning_with_text_as_stop() -> None:
    processor = OutputProcessor()

    decision = processor.assess_success(
        content="Architecture summary complete.",
        usage=UsageMetrics(),
        finish_reason="stop",
        response_items=[
            {
                "type": "reasoning",
                "id": "rs_002",
                "summary": [],
                "encrypted_content": "enc_xyz",
            },
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {"type": "output_text", "text": "Architecture summary complete."}
                ],
            },
        ],
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.finish_reason == "stop"
    assert decision.content == "Architecture summary complete."


def test_output_processor_marks_commentary_phase_as_incomplete() -> None:
    processor = OutputProcessor()

    decision = processor.assess_success(
        content="I'll inspect the repo first.",
        usage=UsageMetrics(),
        finish_reason="stop",
        response_items=[
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "phase": "commentary",
                "content": [{"type": "output_text", "text": "I'll inspect"}],
            }
        ],
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.finish_reason == "incomplete"
    assert decision.content == "I'll inspect the repo first."


def test_output_processor_marks_in_progress_status_as_incomplete() -> None:
    processor = OutputProcessor()

    decision = processor.assess_success(
        content="Still working...",
        usage=UsageMetrics(),
        finish_reason="stop",
        response_items=[
            {
                "type": "message",
                "role": "assistant",
                "status": "in_progress",
                "content": [{"type": "output_text", "text": "Still working..."}],
            }
        ],
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.finish_reason == "incomplete"
    assert decision.content == "Still working..."


def test_output_processor_keeps_leaked_text_without_a_real_tool_call() -> None:
    processor = OutputProcessor()
    leaked = (
        'I\'ll call the executor.\nto=functions.exec_command {"cmd": "ls -la"}\nDone.'
    )

    decision = processor.assess_success(
        content=leaked,
        usage=UsageMetrics(),
        finish_reason="stop",
        response_items=[
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": leaked}],
            }
        ],
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.finish_reason == "stop"
    assert decision.content == leaked


def test_output_processor_keeps_leaked_text_when_real_tool_calls_exist() -> None:
    processor = OutputProcessor()
    leaked = 'I\'ll call tooling.\nto=functions.exec_command {"cmd": "ls -la"}'

    decision = processor.assess_success(
        content=leaked,
        usage=UsageMetrics(),
        finish_reason="tool_calls",
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.finish_reason == "tool_calls"
    assert decision.content == leaked


def test_output_processor_keeps_normal_text() -> None:
    processor = OutputProcessor()
    normal_text = "Here is the answer."

    decision = processor.assess_success(
        content=normal_text,
        usage=UsageMetrics(),
        finish_reason="stop",
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.finish_reason == "stop"
    assert decision.content == normal_text


def test_output_processor_accepts_empty_content_with_a_real_tool_call() -> None:
    processor = OutputProcessor()

    decision = processor.assess_success(
        content="",
        usage=UsageMetrics(),
        finish_reason="stop",
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.finish_reason == "stop"
    assert decision.content == ""


def test_output_processor_preserves_empty_content_without_a_tool_call() -> None:
    processor = OutputProcessor()

    decision = processor.assess_success(
        content="",
        usage=UsageMetrics(),
        finish_reason="stop",
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.failure is None
    assert decision.content == ""


def test_output_processor_normalizes_provider_end_turn_to_canonical_stop() -> None:
    decision = OutputProcessor().assess_success(
        content="The requested work is complete.",
        usage=UsageMetrics(),
        finish_reason="end_turn",
    )

    assert decision.status is InferenceDecisionStatus.ACCEPT
    assert decision.finish_reason == "stop"


def test_output_processor_output_cap_failure_signal() -> None:
    processor = OutputProcessor()
    signal = processor.assess_failure(
        ProviderError(
            category=ProviderErrorCategory.RESPONSE,
            code=ProviderErrorCode.INVALID_RESPONSE,
            summary="Provider rejected output budget",
            location="test.fake_provider.complete",
            context={
                "details": "max_tokens: 32768 > context_window: 200000 - "
                "input_tokens: 190000 = available_tokens: 10000"
            },
        )
    )

    assert signal.kind is FailureKind.OUTPUT_CAP_EXCEEDED
    assert signal.available_output_tokens == 10000


def test_output_processor_prompt_too_long_failure_signal() -> None:
    processor = OutputProcessor()
    signal = processor.assess_failure(
        ProviderError(
            category=ProviderErrorCategory.RESPONSE,
            code=ProviderErrorCode.INVALID_RESPONSE,
            summary="Provider rejected prompt",
            location="test.fake_provider.complete",
            context={"details": "prompt is too long: 205000 tokens > 200000 maximum"},
        )
    )

    assert signal.kind is FailureKind.PROMPT_TOO_LONG
    assert signal.available_output_tokens is None
