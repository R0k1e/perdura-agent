from __future__ import annotations

from helpers.config_service import build_test_runtime_config
from perdura.abi.plugin.provider import (
    ProviderCapability,
    WireProtocol,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.input_processor import InputProcessor
from perdura.kernel.execution.profile_config import ModelConfig


def _codex_config() -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex",
        models={
            "codex": ModelConfig(
                model_name="gpt-5.5",
                provider="openai-codex",
                api_base="https://chatgpt.com/backend-api/codex/",
            )
        },
    )


def _chat_config() -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="chat",
        models={
            "chat": ModelConfig(
                model_name="gpt-4o-mini",
                provider="openai",
                api_base="https://api.openai.com/v1/",
            )
        },
    )


def test_debug_request_url_uses_codex_responses_path() -> None:
    processor = InputProcessor(
        _codex_config(),
        model_name="codex",
        provider_capability_resolver=lambda provider_name: ProviderCapability(
            provider_name=provider_name,
            wire_protocol=WireProtocol.OPENAI_RESPONSES,
        ),
    )
    request = processor.build_request([{"role": "user", "content": "hi"}])

    assert (
        request.debug_request_url == "https://chatgpt.com/backend-api/codex/responses"
    )


def test_debug_request_url_uses_chat_completions_path() -> None:
    processor = InputProcessor(
        _chat_config(),
        model_name="chat",
        provider_capability_resolver=lambda provider_name: ProviderCapability(
            provider_name=provider_name,
            wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
        ),
    )
    request = processor.build_request([{"role": "user", "content": "hi"}])

    assert request.debug_request_url == "https://api.openai.com/v1/chat/completions"


def test_debug_request_url_uses_injected_provider_capability_resolver() -> None:
    processor = InputProcessor(
        _chat_config(),
        model_name="chat",
        provider_capability_resolver=lambda provider_name: ProviderCapability(
            provider_name=provider_name,
            wire_protocol=WireProtocol.OPENAI_RESPONSES,
            debug_default_base_url="https://debug.example/v1",
        ),
    )
    request = processor.build_request([{"role": "user", "content": "hi"}])

    assert request.debug_request_url == "https://api.openai.com/v1/responses"
