from __future__ import annotations

import asyncio

from perdura.abi.plugin.provider import (
    ProviderInferenceConfig,
    ProviderModelConfig,
    ReasoningEffort,
)
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider.service import (
    ClaudeCodeSubscriptionService,
)
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexResponsesEvent,
    CodexSubscriptionService,
)


class Token:
    def resolve_access_token(self, model_config):
        return "fixture-token"

    def resolve_credentials(self, model_config):
        return CodexCredentials(
            access_token="fixture-token", account_id="fixture-account"
        )


class ClaudeClient:
    def __init__(self):
        self.payload = None

    async def stream_events(self, *, access_token, payload, timeout):
        self.payload = payload
        yield {
            "type": "message_start",
            "message": {
                "id": "fixture",
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": "claude-opus-4-8",
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        }
        yield {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        }
        yield {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "ok"},
        }
        yield {"type": "content_block_stop", "index": 0}
        yield {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 1},
        }
        yield {"type": "message_stop"}


class CodexClient:
    def __init__(self):
        self.payload = None

    async def stream_events(self, **kwargs):
        self.payload = kwargs["payload"]
        yield CodexResponsesEvent(
            event="response.completed", data={"response": {"output_text": "ok"}}
        )


def request_payload(config):
    client = ClaudeClient() if config.provider == "claude-code" else CodexClient()
    inference = ProviderInferenceConfig(
        default_model_id="model", seed=0, models={"model": config}
    )
    service = (
        ClaudeCodeSubscriptionService(
            inference, "model", token_provider=Token(), http_client=client
        )
        if config.provider == "claude-code"
        else CodexSubscriptionService(inference, "model", client, Token())
    )

    async def complete():
        return await service.complete(
            [{"role": "user", "content": "hi"}],
            deadline=create_local_deadline(60),
            stream_idle_timeout_seconds=60,
            model_name="model",
        )

    asyncio.run(complete()).unwrap()
    return client.payload


def test_model_config_parses_effort_from_dict() -> None:
    assert (
        ModelConfig.model_validate(
            {"model_name": "x", "provider": "p", "reasoning_effort": "max"}
        ).reasoning_effort
        is ReasoningEffort.MAX
    )
    assert ModelConfig(model_name="x", provider="p").reasoning_effort is None


def test_claude_payload_translates_effort_to_output_config() -> None:
    with_effort = request_payload(
        ProviderModelConfig(
            model_name="claude-opus-4-8",
            provider="claude-code",
            reasoning_effort=ReasoningEffort.XHIGH.value,
        )
    )
    without_effort = request_payload(
        ProviderModelConfig(
            model_name="claude-opus-4-8",
            provider="claude-code",
        )
    )
    assert with_effort["output_config"] == {"effort": "xhigh"}
    assert "output_config" not in without_effort


def test_codex_payload_translates_effort_to_reasoning() -> None:
    config = ProviderModelConfig(
        model_name="gpt-5.5",
        provider="openai-codex",
        reasoning_effort=ReasoningEffort.HIGH.value,
    )

    payload = request_payload(config)

    assert payload["reasoning"] == {"effort": "high", "context": "current_turn"}


def test_codex_payload_merges_effort_into_existing_reasoning() -> None:
    config = ProviderModelConfig(
        model_name="gpt-5.5",
        provider="openai-codex",
        reasoning_effort=ReasoningEffort.LOW.value,
        args={"reasoning": {"summary": "auto", "effort": "high"}},
    )

    payload = request_payload(config)

    assert payload["reasoning"] == {
        "summary": "auto",
        "effort": "low",
        "context": "current_turn",
    }
