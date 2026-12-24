from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from helpers.config_service import build_test_runtime_config
from perdura.abi.plugin.provider import LLMMessage, ReasoningEffort
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.service import LiteLLMService


def _service_for_provider(
    provider: str,
    *,
    model_name: str = "x-model",
    api_base: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,
) -> LiteLLMService:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=model_name,
        models={
            model_name: ModelConfig(
                model_name=model_name,
                provider=provider,
                api_base=api_base,
                stream=False,
                reasoning_effort=reasoning_effort,
            )
        },
    )
    return LiteLLMService(project_provider_config(config, {}), model_name)


def _request(
    service: LiteLLMService,
    messages: list[LLMMessage],
    temperature: float,
    request_kwargs: dict[str, object],
) -> dict[str, object]:
    captured: dict[str, object] = {}

    async def respond(**kwargs: object) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            output=[
                SimpleNamespace(
                    type="message",
                    content=[SimpleNamespace(type="output_text", text="ok")],
                )
            ],
            output_text="ok",
            status="completed",
            usage=None,
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("litellm.acompletion", respond)
        patch.setattr("litellm.aresponses", respond)

        async def complete():
            return await service.complete(
                messages,
                temperature,
                request_kwargs=request_kwargs,
                deadline=create_local_deadline(60),
                stream_idle_timeout_seconds=60,
                model_name=service.model_name,
            )

        result = asyncio.run(complete())
    result.unwrap()
    return captured


def test_model_reasoning_effort_reaches_chat_and_request() -> None:
    service = _service_for_provider(
        "openai",
        reasoning_effort=ReasoningEffort.HIGH,
    )

    chat = _request(
        service,
        [{"role": "user", "content": "hello"}],
        0.0,
        {"reasoning_effort": "low"},
    )
    responses = _request(
        _service_for_provider("responses", reasoning_effort=ReasoningEffort.HIGH),
        [{"role": "user", "content": "hello"}],
        0.0,
        {"reasoning_effort": "low"},
    )

    assert chat["reasoning_effort"] == "high"
    assert responses["reasoning"] == {"effort": "high", "context": "current_turn"}
    assert "reasoning_effort" not in responses


@pytest.mark.parametrize("provider", ["openai", "unknown-provider"])
def test_provider_preserves_extra_body(provider: str) -> None:
    service = _service_for_provider(
        provider, api_base="http://undeclared-provider.example/v1"
    )
    payload = _request(
        service,
        [{"role": "user", "content": "hello"}],
        0.8,
        {"extra_body": {"custom": True}},
    )
    assert payload["extra_body"]["custom"] is True


def test_gpt5_system_role_is_promoted_to_developer() -> None:
    service = _service_for_provider("openai", model_name="gpt-5.4")
    payload = _request(
        service,
        [
            {"role": "system", "content": "Be helpful."},
            {"role": "user", "content": "hello"},
        ],
        0.8,
        {},
    )

    assert payload["messages"][0]["role"] == "developer"
    assert payload["messages"][1]["role"] == "user"


def test_non_gpt5_system_role_is_preserved() -> None:
    service = _service_for_provider(
        "anthropic",
        model_name="anthropic/claude-sonnet-4.6",
    )
    payload = _request(
        service,
        [
            {"role": "system", "content": "Be helpful."},
            {"role": "user", "content": "hello"},
        ],
        0.8,
        {},
    )

    assert payload["messages"][0]["role"] == "system"
