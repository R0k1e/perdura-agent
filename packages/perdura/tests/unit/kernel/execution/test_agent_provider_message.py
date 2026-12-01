"""A replayed turn carries only the call its Step ran (ONE-CALL-005)."""

from __future__ import annotations

from perdura.abi.plugin.provider import (
    ModelAdditionalCall,
    ModelCompletion,
    ModelToolCall,
    UsageMetrics,
)
from perdura.kernel.execution.agent_provider_message import (
    AgentProviderRole,
    ObservationParts,
    replayed_call_messages,
)


def _call(call_id: str) -> ModelToolCall:
    return ModelToolCall(
        call_id=call_id, name="execute_python", arguments={"code": "print(1)"}
    )


def test_a_reply_with_later_calls_replays_only_its_first() -> None:
    completion = ModelCompletion(
        content="",
        usage=UsageMetrics(),
        finish_reason="stop",
        tool_calls=(_call("call_a"),),
        additional_calls=(ModelAdditionalCall(call_id="call_b", arguments="{}"),),
    )

    assistant, result = replayed_call_messages(
        completion, ObservationParts(content="ran", segments=(), media=())
    )

    assert assistant.tool_calls == (_call("call_a"),)
    assert (result.role, result.tool_call_id) == (AgentProviderRole.TOOL, "call_a")


def test_a_record_holding_two_tool_calls_replays_its_first() -> None:
    completion = ModelCompletion(
        content="",
        usage=UsageMetrics(),
        finish_reason="stop",
        tool_calls=(_call("call_a"), _call("call_b")),
    )

    assistant, result = replayed_call_messages(
        completion, ObservationParts(content="ran", segments=(), media=())
    )

    assert assistant.tool_calls == (_call("call_a"),)
    assert result.tool_call_id == "call_a"
