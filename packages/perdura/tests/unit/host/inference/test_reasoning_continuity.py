from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator

from perdura.abi.plugin.provider import (
    LLMMessage,
    ModelReasoningContinuity,
    ProviderInferenceConfig,
    ProviderModelConfig,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexResponsesEvent,
    CodexSubscriptionService,
)


class _Credentials:
    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials:
        return CodexCredentials(access_token="test-token", account_id="test-account")


class _Responses:
    def __init__(self) -> None:
        self.payload: dict[str, object] = {}

    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float | None,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        self.payload = payload
        yield CodexResponsesEvent(
            event="response.completed",
            data={"response": {"output_text": "ok"}},
        )


def _request_payload(
    config: ProviderModelConfig, messages: list[LLMMessage] | None = None
) -> dict[str, object]:
    client = _Responses()
    service = CodexSubscriptionService(
        ProviderInferenceConfig(
            default_model_id="codex", seed=0, models={"codex": config}
        ),
        "codex",
        client,
        _Credentials(),
    )

    async def complete():
        return await service.complete(
            messages if messages is not None else [{"role": "user", "content": "hi"}],
            deadline=create_local_deadline(60),
            stream_idle_timeout_seconds=60,
            model_name="codex",
        )

    result = asyncio.run(complete())
    result.unwrap()
    return client.payload


def test_codex_payload_limits_reasoning_to_current_turn() -> None:
    config = ProviderModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        args={"reasoning": {"context": "all_turns", "effort": "high"}},
    )
    payload = _request_payload(config)
    assert payload["reasoning"] == {"context": "current_turn", "effort": "high"}
    assert payload.get("include", []) == []


def test_codex_retained_call_sends_no_earlier_reasoning() -> None:
    payload = _request_payload(
        ProviderModelConfig(model_name="gpt-5.5", provider=OPENAI_CODEX_PROVIDER),
        [
            {"role": "user", "content": "Start."},
            {
                "role": "assistant",
                "content": "",
                "reasoning_continuity": ModelReasoningContinuity(
                    model_id="gpt-5.5",
                    items=[{"type": "reasoning", "encrypted_content": "opaque"}],
                ),
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "execute_python", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "done"},
            {"role": "user", "content": "Next Step."},
        ],
    )
    assert [item.get("type") or item.get("role") for item in payload["input"]] == [
        "user",
        "function_call",
        "function_call_output",
        "user",
    ]
    assert payload["reasoning"] == {"context": "current_turn"}
