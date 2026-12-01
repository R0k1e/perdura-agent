from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from helpers.config_service import build_test_runtime_config
from helpers.mock_provider import ChatSdkStream
from perdura.abi.plugin.media_delivery import MEDIA_HISTORY_KEY
from perdura.abi.plugin.provider import (
    LLMMessage,
    PromptCacheBoundary,
    PromptCacheDirective,
    ProviderErrorCategory,
    ProviderErrorCode,
    fingerprint_prompt_cache_prefix,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.infra.runtime.inference.retry import is_retryable_inference_error
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.plugins.builtin.litellm.service import (
    LiteLLMService,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.secrets import EnvRef, SecretName

ModelResponse = _litellm_bind("litellm", "ModelResponse")
APIError = _litellm_bind("litellm.exceptions", "APIError")
MidStreamFallbackError = _litellm_bind("litellm.exceptions", "MidStreamFallbackError")


def _make_config(
    *, default_model_id: str = "test-model", stream: bool = True
) -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=default_model_id,
        models={
            "test-model": ModelConfig(
                model_name="test-model",
                provider="openai",
                stream=stream,
            )
        },
    )


class _EmptyStopStream:
    def __aiter__(self) -> _EmptyStopStream:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if hasattr(self, "_done"):
            raise StopAsyncIteration
        self._done = True
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=""),
                    finish_reason="stop",
                )
            ],
            usage=None,
        )


class _ChunkStream:
    def __init__(self, chunks: list[str]) -> None:
        self._chunks = chunks
        self.index = 0

    def __aiter__(self) -> _ChunkStream:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if self.index >= len(self._chunks):
            raise StopAsyncIteration
        content = self._chunks[self.index]
        self.index = self.index + 1
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=content),
                    finish_reason=None,
                )
            ],
            usage=None,
        )


@pytest.mark.asyncio
async def test_build_completion_kwargs_preserves_full_image_url_payload() -> None:
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")
    image_url = "data:image/png;base64," + ("b" * 2048)
    messages: list[LLMMessage] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {"url": image_url},
                }
            ],
        }
    ]

    kwargs = await _sent_request(
        service, messages, temperature=0.0, request_kwargs={}, timeout=60.0
    )

    assert kwargs["messages"] == messages
    assert kwargs["num_retries"] == 0


@pytest.mark.asyncio
async def test_build_completion_kwargs_uses_provider_prefixed_model_name_once() -> None:
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "hello"}],
        temperature=0.0,
        request_kwargs={},
        timeout=60.0,
    )

    assert kwargs["model"] == "openai/test-model"


@pytest.mark.asyncio
async def test_build_completion_kwargs_does_not_double_prefix_model_name() -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="prefixed-model",
        models={
            "prefixed-model": ModelConfig(
                model_name="openai/gpt-4.1-mini",
                provider="openai",
                stream=True,
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "prefixed-model")

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "hello"}],
        temperature=0.0,
        request_kwargs={},
        timeout=60.0,
    )

    assert kwargs["model"] == "openai/gpt-4.1-mini"


@pytest.mark.asyncio
async def test_build_completion_kwargs_prefers_model_level_api_base_and_api_key_over_global() -> (
    None
):
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="test-model",
        models={
            "test-model": ModelConfig(
                model_name="test-model",
                provider="openai",
                api_base="https://model.example/v1",
                api_key=EnvRef(env_name=SecretName("MODEL_KEY")),
                stream=True,
            )
        },
    )
    service = LiteLLMService(
        project_provider_config(config, {"MODEL_KEY": "model-key"}),
        "test-model",
    )

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "hello"}],
        temperature=0.0,
        request_kwargs={},
        timeout=60.0,
    )

    assert kwargs["api_base"] == "https://model.example/v1"
    assert kwargs["api_key"] == "model-key"


@pytest.mark.asyncio
async def test_build_completion_kwargs_derives_the_same_key_regardless_of_extended_boundary() -> (
    None
):
    """LiteLLM's installed protocol has no proven explicit-breakpoint
    realization, so `directive.extended` must not change the derived
    `prompt_cache_key`."""

    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="alias-model",
        models={
            "alias-model": ModelConfig(
                model_name="gpt-4.1-mini",
                provider="openai",
                stream=True,
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "alias-model")
    routing_fingerprint = fingerprint_prompt_cache_prefix(
        system_role="system",
        system_content="system",
        first_user_prefix="stable",
    )
    without_extended = PromptCacheDirective(
        message_index=1,
        content_characters=len("stable"),
        fingerprint=routing_fingerprint,
    )
    with_extended = PromptCacheDirective(
        message_index=1,
        content_characters=len("stable"),
        fingerprint=routing_fingerprint,
        extended=PromptCacheBoundary(
            message_index=1,
            content_characters=len("stable\nlive"),
            fingerprint=fingerprint_prompt_cache_prefix(
                system_role="system",
                system_content="system",
                first_user_prefix="stable\nlive",
            ),
        ),
    )

    kwargs_without = await _sent_request(
        service,
        [{"role": "user", "content": "hello"}],
        temperature=0.0,
        request_kwargs={"prompt_cache_directive": without_extended},
        timeout=60.0,
    )
    kwargs_with = await _sent_request(
        service,
        [{"role": "user", "content": "hello"}],
        temperature=0.0,
        request_kwargs={"prompt_cache_directive": with_extended},
        timeout=60.0,
    )

    assert kwargs_with["prompt_cache_key"] == kwargs_without["prompt_cache_key"]


@pytest.mark.asyncio
async def test_build_completion_kwargs_rejects_caller_prompt_cache_key() -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="alias-model",
        models={
            "alias-model": ModelConfig(
                model_name="gpt-4.1-mini",
                provider="openai",
                args={"prompt_cache_key": "perdura:custom-key"},
                stream=True,
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "alias-model")

    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(60),
        stream_idle_timeout_seconds=60,
        model_name=service.model_name,
        request_kwargs={},
    )
    error = result.failure()
    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert error.provider_called is False


@pytest.mark.asyncio
async def test_build_completion_kwargs_preserves_explicit_temperature_and_seed() -> (
    None
):
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="test-model",
        seed=123,
        models={
            "test-model": ModelConfig(
                model_name="test-model",
                provider="openai",
                args={"temperature": 0.7, "seed": 999},
                stream=True,
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "test-model")

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "hello"}],
        temperature=0.0,
        request_kwargs={},
        timeout=60.0,
    )

    assert kwargs["temperature"] == 0.7
    assert kwargs["seed"] == 999


@pytest.mark.asyncio
async def test_build_responses_kwargs_moves_system_messages_to_instructions() -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="responses-model",
        models={
            "responses-model": ModelConfig(
                model_name="gpt-5-mini",
                provider="responses",
                stream=False,
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "responses-model")
    messages: list[LLMMessage] = [
        {"role": "system", "content": "first system"},
        {
            "role": "system",
            "content": [{"type": "text", "text": "second system"}],
        },
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "draft"},
    ]

    kwargs = await _sent_request(
        service, messages, temperature=0.0, request_kwargs={}, timeout=60.0
    )

    assert kwargs["instructions"] == "first system\n\nsecond system"
    assert kwargs["num_retries"] == 0
    assert kwargs["input"] == [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "hello"}],
        },
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "draft"}],
        },
    ]
    assert kwargs["store"] is False


@pytest.mark.asyncio
async def test_build_responses_kwargs_rejects_caller_prompt_cache_key() -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="responses-model",
        models={
            "responses-model": ModelConfig(
                model_name="gpt-5-mini",
                provider="responses",
                args={"prompt_cache_key": "perdura:responses-custom"},
                stream=False,
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "responses-model")

    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(60),
        stream_idle_timeout_seconds=60,
        model_name=service.model_name,
        request_kwargs={},
    )
    error = result.failure()
    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert error.provider_called is False


@pytest.mark.asyncio
async def test_build_responses_kwargs_uses_provider_prefix() -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="responses-model",
        models={
            "responses-model": ModelConfig(
                model_name="gpt-5-mini",
                provider="responses",
                stream=False,
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "responses-model")

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "hello"}],
        temperature=0.0,
        request_kwargs={},
        timeout=60.0,
    )

    assert kwargs["model"] == "openai/gpt-5-mini"


@pytest.mark.asyncio
async def test_build_responses_kwargs_prefers_model_level_api_base_and_api_key_over_global() -> (
    None
):
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="responses-model",
        models={
            "responses-model": ModelConfig(
                model_name="gpt-5-mini",
                provider="responses",
                api_base="https://model.example/v1",
                api_key=EnvRef(env_name=SecretName("MODEL_KEY")),
                stream=False,
            )
        },
    )
    service = LiteLLMService(
        project_provider_config(config, {"MODEL_KEY": "model-key"}),
        "responses-model",
    )

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "hello"}],
        temperature=0.0,
        request_kwargs={},
        timeout=60.0,
    )

    assert kwargs["api_base"] == "https://model.example/v1"
    assert kwargs["api_key"] == "model-key"


def _media_capable_config(
    *, default_model_id: str = "test-model", provider: str = "anthropic"
) -> ExperimentConfig:
    """A single-model config for a given `provider`, overriding
    `_make_config()`'s hardcoded `provider="openai"` default. Also used with
    `provider="custom"` for the negative case: the neutral profile
    deliberately declares no media capability shape, unlike `openai`/`anthropic`, which each name one real, vision-capable
    endpoint. Media-resolution tests need to pick their provider deliberately
    now that `_build_generation_kwargs` consults `MediaCapabilityRegistry`
    instead of a hardcoded `image/`-prefix check.
    """
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=default_model_id,
        models={
            default_model_id: ModelConfig(
                model_name=default_model_id,
                provider=provider,
            )
        },
    )


@pytest.mark.asyncio
async def test_build_generation_kwargs_rejects_non_image_media_ref_content_blocks(
    tmp_path: Path,
) -> None:
    """A `media_ref` of a media type litellm has no renderer for (audio) is left
    unresolved and must fail loudly through MediaBoundaryError, before any
    provider dispatch, rather than forwarding the unrecognized block to the SDK."""

    service = LiteLLMService(
        project_provider_config(_media_capable_config(), {}), "test-model"
    )
    audio_path = tmp_path / "x.mp3"
    audio_bytes = b"ID3unsupported-audio-payload"
    audio_path.write_bytes(audio_bytes)
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(audio_bytes)
    resource_id = derive_resource_id(IdempotencyKey(f"shown-audio:{stored.digest}"))
    messages: list[LLMMessage] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look at this"},
                {
                    "type": "media_ref",
                    "path": str(store.resolve_content_path(stored.locator)),
                    "filename": "x.mp3",
                    "media_type": "audio/mpeg",
                    "sha256": str(stored.digest),
                    "source_path": str(audio_path),
                    "resource_id": str(resource_id),
                },
            ],
        },
    ]

    result = await service.complete(
        messages,
        deadline=create_local_deadline(60),
        stream_idle_timeout_seconds=60,
        model_name=service.model_name,
        request_kwargs={},
    )
    error = result.failure()
    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert error.provider_called is False


@pytest.mark.asyncio
async def test_build_generation_kwargs_rejects_media_types_no_capability_declares(
    tmp_path: Path,
) -> None:
    """A media type no litellm provider declares capability for is rejected
    through the registry lookup, not a hardcoded type-name check.
    Targets `custom`, which deliberately declares no media capability at all."""

    service = LiteLLMService(
        project_provider_config(_media_capable_config(provider="custom"), {}),
        "test-model",
    )
    audio_path = tmp_path / "clip.mp3"
    audio_bytes = b"ID3unsupported-audio-payload"
    audio_path.write_bytes(audio_bytes)
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(audio_bytes)
    resource_id = derive_resource_id(IdempotencyKey(f"shown-audio:{stored.digest}"))
    messages: list[LLMMessage] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "media_ref",
                    "path": str(store.resolve_content_path(stored.locator)),
                    "filename": "clip.mp3",
                    "media_type": "audio/mpeg",
                    "sha256": str(stored.digest),
                    "source_path": str(audio_path),
                    "resource_id": str(resource_id),
                },
            ],
        },
    ]

    result = await service.complete(
        messages,
        deadline=create_local_deadline(60),
        stream_idle_timeout_seconds=60,
        model_name=service.model_name,
        request_kwargs={},
    )
    error = result.failure()
    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert error.provider_called is False


@pytest.mark.asyncio
async def test_build_generation_kwargs_resolves_an_image_media_ref_to_a_real_image_url_block(
    tmp_path: Path,
) -> None:
    """An image media_ref block resolves to litellm's own image_url shape,
    with the real file bytes at its path base64-encoded verbatim -- no
    placeholder, no re-derivation."""

    image_path = tmp_path / "photo.png"
    image_bytes = b"\x89PNG\r\n\x1a\nfake-photo-payload"
    image_path.write_bytes(image_bytes)
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(image_bytes)
    resource_id = derive_resource_id(IdempotencyKey(f"shown-image:{stored.digest}"))

    service = LiteLLMService(
        project_provider_config(_media_capable_config(), {}), "test-model"
    )
    messages: list[LLMMessage] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look at this"},
                {
                    "type": "media_ref",
                    "path": str(store.resolve_content_path(stored.locator)),
                    "filename": "photo.png",
                    "media_type": "image/png",
                    "sha256": str(stored.digest),
                    "source_path": str(image_path),
                    "resource_id": str(resource_id),
                },
            ],
        },
    ]

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    sent_messages = completion_kwargs["messages"]
    content = sent_messages[0]["content"]
    assert content[0] == {"type": "text", "text": "look at this"}
    image_block = content[1]
    assert image_block["type"] == "image_url"
    expected_url = (
        f"data:image/png;base64,{base64.b64encode(image_bytes).decode('ascii')}"
    )
    assert image_block["image_url"]["url"] == expected_url


@pytest.mark.asyncio
async def test_complete_reports_empty_completion_as_typed_response_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    async def _fake_acompletion(**_: object) -> ChatSdkStream[SimpleNamespace]:
        return ChatSdkStream(_EmptyStopStream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    result = await service.complete(
        [{"role": "user", "content": "Return executable code."}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs={"stop": ["STOP"]},
    )

    completion = result.unwrap()
    assert completion.content == ""
    assert not completion.tool_calls


@pytest.mark.asyncio
async def test_complete_reports_stream_empty_choices_as_non_retryable_response_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    class _EmptyChoicesStream:
        def __aiter__(self) -> _EmptyChoicesStream:
            return self

        async def __anext__(self) -> SimpleNamespace:
            if hasattr(self, "_done"):
                raise StopAsyncIteration
            self._done = True
            return SimpleNamespace(choices=[])

    async def _fake_acompletion(**_: object) -> ChatSdkStream[SimpleNamespace]:
        return ChatSdkStream(_EmptyChoicesStream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    result = await service.complete(
        [{"role": "user", "content": "Return executable code."}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
    )

    completion = result.unwrap()
    assert completion.content == ""
    assert not completion.tool_calls


@pytest.mark.asyncio
async def test_complete_reports_non_stream_empty_choices_as_non_retryable_response_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = LiteLLMService(
        project_provider_config(_make_config(stream=False), {}), "test-model"
    )

    async def _fake_acompletion(**_: object) -> SimpleNamespace:
        return SimpleNamespace(choices=[])

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    result = await service.complete(
        [{"role": "user", "content": "Return executable code."}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
    )

    error = result.failure()
    assert error.category is ProviderErrorCategory.RESPONSE
    assert error.code is ProviderErrorCode.INVALID_RESPONSE
    assert error.context["response_shape"] == "choices_empty"
    assert not is_retryable_inference_error(error)


@pytest.mark.asyncio
async def test_complete_maps_timeout_to_typed_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    async def _fake_acompletion(**_: object) -> object:
        raise TimeoutError("provider exceeded deadline")

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
    )

    error = result.failure()
    assert error.category is ProviderErrorCategory.TRANSPORT
    assert error.code is ProviderErrorCode.TIMEOUT
    assert error.summary == "provider exceeded deadline"
    assert error.context["error_type"] == "TimeoutError"


@pytest.mark.asyncio
async def test_complete_truncates_stream_at_local_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")
    stream = _ChunkStream(
        [
            "print('ok')",
            "\nSTOP leftover",
            "\nprint('should not be consumed')",
        ]
    )

    async def _fake_acompletion(**_: object) -> ChatSdkStream[SimpleNamespace]:
        return ChatSdkStream(stream)

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    result = await service.complete(
        [{"role": "user", "content": "Return executable code."}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs={"stop": ["STOP"]},
    )

    completion = result.unwrap()
    assert completion.content == "print('ok')\n"
    assert completion.finish_reason == "stop"
    assert stream.index == 2


@pytest.mark.asyncio
async def test_complete_truncates_non_streaming_chat_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = LiteLLMService(
        project_provider_config(_make_config(stream=False), {}), "test-model"
    )

    async def _fake_acompletion(**_: object) -> SimpleNamespace:
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="print('ok')\nSTOP leftover"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                input_tokens=3,
                output_tokens=5,
                total_tokens=8,
            ),
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    result = await service.complete(
        [{"role": "user", "content": "Return executable code."}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs={"stop": ["STOP"]},
    )

    completion = result.unwrap()
    assert completion.content == "print('ok')\n"
    assert completion.usage.total_tokens == 8
    assert completion.finish_reason == "stop"


@pytest.mark.asyncio
async def test_complete_uses_non_streaming_completion_when_model_disables_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = LiteLLMService(
        project_provider_config(_make_config(stream=False), {}), "test-model"
    )
    captured_kwargs: dict[str, object] = {}

    async def _fake_acompletion(**kwargs: object) -> SimpleNamespace:
        captured_kwargs.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="print('ok')\n"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                input_tokens=3,
                output_tokens=5,
                total_tokens=8,
            ),
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    result = await service.complete(
        [{"role": "user", "content": "Return executable code."}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs={"stop": ["STOP"]},
    )
    completion = result.unwrap()
    assert completion.content == "print('ok')\n"
    assert completion.usage.total_tokens == 8
    assert completion.finish_reason == "stop"
    assert captured_kwargs["stop"] == ["STOP"]


class _BadRequestError(Exception):
    """Stands in for litellm.BadRequestError, matched by class name."""


class _GatewayBadRequestError(_BadRequestError):
    """A gateway-wrapped upstream context rejection."""

    def __init__(self) -> None:
        super().__init__(
            "litellm.BadRequestError: upstream error: "
            '{"type":"invalid_request_error",'
            '"code":"context_length_exceeded",'
            '"message":"Your input exceeds the context window"}'
        )
        self.body = {
            "status_code": 400,
            "code": "500",
            "type": "upstream_error",
            "body": (
                '{"message":"upstream error: \\"code\\":\\"context_length_exceeded\\""}'
            ),
        }


class _ContextWindowExceededError(Exception):
    """Stands in for litellm.ContextWindowExceededError."""


class _NotFoundError(Exception):
    """Stands in for litellm.NotFoundError."""


class _APIConnectionError(Exception):
    """Stands in for a genuine transport failure."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _BadRequestError("provider rejected the request"),
        _NotFoundError("no such model"),
    ],
)
async def test_a_rejected_request_is_not_retried_as_transient_pressure(
    error: Exception,
) -> None:
    """A 4xx says the request itself is unacceptable, so resending it cannot help.

    These used to fall through to TRANSPORT_FAILED, which the retry policy
    treats as transient. The runtime then retried ten times with capped
    exponential backoff -- roughly 300s of sleeping before surfacing a verdict
    that was already final on the first attempt.
    """
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    provider_error = await _failed_request(service, error)

    assert provider_error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert provider_error.category is ProviderErrorCategory.CONFIGURATION
    assert not is_retryable_inference_error(provider_error)


def _api_error(status_code: int) -> APIError:
    return APIError(
        status_code=status_code,
        message="in-stream error event",
        llm_provider="openai",
        model="test-model",
    )


def _mid_stream_error(original: Exception | None) -> MidStreamFallbackError:
    return MidStreamFallbackError(
        message="stream failed after the first chunk",
        model="test-model",
        llm_provider="openai",
        original_exception=original,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _api_error(400),
        _api_error(404),
        _api_error(422),
        _mid_stream_error(_api_error(400)),
        _mid_stream_error(_api_error(422)),
    ],
    ids=[
        "bare-400",
        "bare-404",
        "bare-422",
        "mid-stream-original-400",
        "mid-stream-original-422",
    ],
)
async def test_a_client_error_status_is_a_rejection_not_transport_pressure(
    error: Exception,
) -> None:
    """A litellm in-stream 4xx surfaces as a bare APIError or a MidStreamFallbackError.

    Neither class name says "rejected", but both carry the upstream status, so
    the status alone proves the request itself was refused.
    """
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    provider_error = await _failed_request(service, error)

    assert provider_error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert provider_error.category is ProviderErrorCategory.CONFIGURATION
    assert not is_retryable_inference_error(provider_error)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (_api_error(408), ProviderErrorCode.TRANSPORT_FAILED),
        (_api_error(429), ProviderErrorCode.TRANSPORT_FAILED),
        # The upstream answered that it cannot serve now: unavailable.
        (_api_error(500), ProviderErrorCode.UNAVAILABLE),
        (_mid_stream_error(_api_error(500)), ProviderErrorCode.UNAVAILABLE),
        # A mid-stream failure with no original states no upstream answer.
        (_mid_stream_error(None), ProviderErrorCode.TRANSPORT_FAILED),
        (
            _mid_stream_error(_api_error(429)),
            ProviderErrorCode.TRANSPORT_FAILED,
        ),
    ],
    ids=[
        "bare-408",
        "bare-429",
        "bare-500",
        "mid-stream-original-500",
        "mid-stream-default-503",
        "mid-stream-original-429",
    ],
)
async def test_a_retryable_status_stays_retryable(
    error: Exception, code: ProviderErrorCode
) -> None:
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    provider_error = await _failed_request(service, error)

    assert provider_error.code is code
    assert is_retryable_inference_error(provider_error)


@pytest.mark.asyncio
async def test_a_client_error_status_does_not_displace_context_overflow() -> None:
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")
    overflow = APIError(
        status_code=400,
        message='{"code":"context_length_exceeded"}',
        llm_provider="openai",
        model="test-model",
    )

    provider_error = await _failed_request(service, _mid_stream_error(overflow))

    assert provider_error.code is ProviderErrorCode.CONTEXT_OVERFLOW
    assert not is_retryable_inference_error(provider_error)


@pytest.mark.asyncio
async def test_a_context_window_exceeded_error_is_classified_as_context_overflow() -> (
    None
):
    """PROVIDER-OVERFLOW-001: a context-length rejection is its own code, not a
    generic configuration rejection, so the continuation builder can route it to
    compaction (PROVIDER-OVERFLOW-002) instead of surfacing an opaque failure.
    """
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    provider_error = await _failed_request(
        service, _ContextWindowExceededError("prompt is longer than the context window")
    )

    assert provider_error.code is ProviderErrorCode.CONTEXT_OVERFLOW
    assert provider_error.category is ProviderErrorCategory.RESPONSE
    assert not is_retryable_inference_error(provider_error)


@pytest.mark.asyncio
async def test_a_gateway_nested_context_length_error_is_classified_as_context_overflow() -> (
    None
):
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    provider_error = await _failed_request(service, _GatewayBadRequestError())

    assert provider_error.code is ProviderErrorCode.CONTEXT_OVERFLOW
    assert provider_error.category is ProviderErrorCategory.RESPONSE
    assert not is_retryable_inference_error(provider_error)


@pytest.mark.asyncio
async def test_instant_inference_quota_bad_request_is_retried_as_capacity_pressure() -> (
    None
):
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    provider_error = await _failed_request(
        service,
        _BadRequestError(
            "OpenAIException - Insufficient quota available for instant inference."
        ),
    )

    assert provider_error.code is ProviderErrorCode.UNAVAILABLE
    assert provider_error.category is ProviderErrorCategory.CAPACITY
    assert is_retryable_inference_error(provider_error)


@pytest.mark.asyncio
async def test_a_transport_failure_is_still_retried() -> None:
    """The narrowing above must not stop genuine transport pressure retrying."""
    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    provider_error = await _failed_request(
        service, _APIConnectionError("connection reset")
    )

    assert provider_error.code is ProviderErrorCode.TRANSPORT_FAILED
    assert is_retryable_inference_error(provider_error)


@pytest.mark.asyncio
async def test_complete_reports_an_empty_sdk_response_as_a_typed_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = LiteLLMService(
        project_provider_config(_make_config(stream=False), {}), "test-model"
    )

    async def _fake_acompletion(**_: object) -> ModelResponse:
        return ModelResponse(model="test-model", choices=[], usage=None)

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
    )
    error = result.failure()
    assert error.category is ProviderErrorCategory.RESPONSE

    assert error.code is ProviderErrorCode.INVALID_RESPONSE
    assert error.context["response_shape"] == "choices_empty"
    assert not is_retryable_inference_error(error)


class _EmptyStopStreamReportingUsage(_EmptyStopStream):
    """An empty completion whose final chunk still reports what was billed."""

    async def __anext__(self) -> SimpleNamespace:
        chunk = await super().__anext__()
        chunk.usage = SimpleNamespace(
            prompt_tokens=10, completion_tokens=5, total_tokens=15
        )
        return chunk


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stream_type", "expected_input_tokens"),
    (
        pytest.param(_EmptyStopStreamReportingUsage, 10, id="reported"),
        pytest.param(_EmptyStopStream, None, id="unreported"),
    ),
)
async def test_an_empty_completion_keeps_the_usage_the_provider_reported(
    monkeypatch: pytest.MonkeyPatch,
    stream_type: type[_EmptyStopStream],
    expected_input_tokens: int | None,
) -> None:
    """A failed inference is still counted (FAILED-USAGE-001)."""

    service = LiteLLMService(project_provider_config(_make_config(), {}), "test-model")

    async def _fake_acompletion(**_: object) -> ChatSdkStream[SimpleNamespace]:
        return ChatSdkStream(stream_type())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )

    result = await service.complete(
        [{"role": "user", "content": "Return executable code."}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
    )

    completion = result.unwrap()
    assert completion.content == ""
    assert completion.usage.input_tokens == expected_input_tokens


async def _sent_request(
    service,
    messages,
    *,
    temperature,
    request_kwargs=None,
    kwargs=None,
    timeout,
    media_history=None,
):
    """Observe the request dispatched by the public completion boundary."""

    captured = []

    async def receive(**arguments):
        captured.append(arguments)
        raise RuntimeError("Recording SDK stops after receiving the request")

    options = dict(request_kwargs if request_kwargs is not None else kwargs or {})
    if media_history is not None:
        options[MEDIA_HISTORY_KEY] = media_history
    with (
        patch("perdura.plugins.builtin.litellm.service.litellm.acompletion", receive),
        patch("perdura.plugins.builtin.litellm.service.litellm.aresponses", receive),
    ):
        result = await service.complete(
            messages,
            temperature=temperature,
            deadline=create_local_deadline(timeout),
            stream_idle_timeout_seconds=timeout,
            model_name=service.model_name,
            request_kwargs=options,
        )
    assert captured, result
    sent = captured[0]
    # The public deadline decreases while request preparation runs.
    assert 0 < sent.pop("timeout") <= timeout
    return sent


async def _failed_request(service, error):
    """Return the public failure produced by a refusing SDK collaborator."""

    async def refuse(**arguments):
        raise error

    with patch("perdura.plugins.builtin.litellm.service.litellm.acompletion", refuse):
        result = await service.complete(
            [{"role": "user", "content": "probe"}],
            deadline=create_local_deadline(60.0),
            stream_idle_timeout_seconds=60.0,
            model_name=service.model_name,
        )
    return result.failure()
