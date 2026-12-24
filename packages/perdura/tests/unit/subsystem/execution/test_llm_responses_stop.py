from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from types import SimpleNamespace

import pytest
from helpers.config_service import build_test_runtime_config
from helpers.mock_provider import ChatSdkStream
from perdura.abi.plugin.provider import (
    LLMMessage,
    ModelCompletion,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.discovery import (
    resolve_litellm_provider_runtime,
)
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.primitive.secrets import EnvRef, SecretName
from returns.result import Result


async def _complete(
    service: LiteLLMService,
    messages: Sequence[LLMMessage],
    **kwargs: object,
) -> Result[ModelCompletion, ProviderError]:
    return await service.complete(
        messages,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs=kwargs,
    )


# ── Provider resolution (single authority: provider name → Responses choice) ──


def test_responses_provider_resolves_to_openai_with_responses_enabled() -> None:
    assert resolve_litellm_provider_runtime("responses") == ("openai", True)


def test_non_responses_provider_keeps_name_without_responses() -> None:
    assert resolve_litellm_provider_runtime("openai") == ("openai", False)
    assert resolve_litellm_provider_runtime("anthropic") == ("anthropic", False)


# ── Fixtures: fake Responses event stream ───────────────────────────────────


def _delta(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="response.output_text.delta", delta=text)


def _usage() -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=11,
        output_tokens=7,
        total_tokens=18,
        input_tokens_details=SimpleNamespace(cached_tokens=4),
    )


def _completed(usage: SimpleNamespace | None) -> SimpleNamespace:
    return SimpleNamespace(
        type="response.completed",
        response=SimpleNamespace(status="completed", usage=usage),
    )


def _incomplete() -> SimpleNamespace:
    return SimpleNamespace(
        type="response.incomplete",
        response=SimpleNamespace(status="incomplete", usage=None),
    )


def _failed(reason: str) -> SimpleNamespace:
    return SimpleNamespace(
        type="response.failed",
        response=SimpleNamespace(
            status="failed",
            usage=None,
            error=reason,
        ),
    )


def _make_service(
    *,
    model_args: dict[str, object] | None = None,
    stream: bool = True,
    api_base: str | None = None,
    api_key: str | None = None,
) -> LiteLLMService:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="responses-model",
        models={
            "responses-model": ModelConfig(
                model_name="gpt-5-mini",
                provider="responses",
                stream=stream,
                api_base=api_base,
                api_key=(
                    EnvRef(env_name=SecretName("MODEL_KEY"))
                    if api_key is not None
                    else None
                ),
                args=dict(model_args or {}),
            )
        },
    )
    secret_values = {"MODEL_KEY": api_key} if api_key is not None else {}
    return LiteLLMService(
        project_provider_config(config, secret_values),
        "responses-model",
    )


def _patch_stream(
    monkeypatch: pytest.MonkeyPatch,
    events: list[SimpleNamespace],
    captured: dict[str, object],
) -> None:
    async def _stream() -> object:
        for event in events:
            yield event

    async def _fake_aresponses(**kwargs: object) -> object:
        captured.update(kwargs)
        return _stream()

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses", _fake_aresponses
    )


# ── INV-OR-1 / INV-OR-2: routing + base/key passthrough ─────────────────────


@pytest.mark.asyncio
async def test_responses_provider_routes_through_aresponses_with_openai_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service()
    captured: dict[str, object] = {}
    _patch_stream(monkeypatch, [_delta("hi"), _completed(_usage())], captured)

    result = await _complete(service, [{"role": "user", "content": "q"}])

    assert result.unwrap().content == "hi"
    assert captured["model"] == "openai/gpt-5-mini"
    assert captured["stream"] is True


@pytest.mark.asyncio
async def test_responses_passes_custom_base_and_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service(
        api_base="https://example/v1",
        api_key="sk-xxx",
    )
    captured: dict[str, object] = {}
    _patch_stream(monkeypatch, [_delta("ok"), _completed(_usage())], captured)

    await _complete(service, [{"role": "user", "content": "q"}])

    assert captured["api_base"] == "https://example/v1"
    assert captured["api_key"] == "sk-xxx"


# ── INV-OR-3: upstream streaming is private to the adapter ────────────────


@pytest.mark.asyncio
async def test_responses_streaming_returns_one_complete_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service()
    captured: dict[str, object] = {}
    _patch_stream(
        monkeypatch,
        [_delta("A"), _delta("B"), _delta("C"), _completed(_usage())],
        captured,
    )

    result = await _complete(service, [{"role": "user", "content": "q"}])

    completion = result.unwrap()
    assert completion.content == "ABC"
    assert completion.finish_reason == "stop"


# ── INV-OR-4: cross-chunk stop truncation ───────────────────────────────────


@pytest.mark.asyncio
async def test_responses_streaming_truncates_across_chunk_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service()
    captured: dict[str, object] = {}
    _patch_stream(
        monkeypatch,
        [_delta("bo"), _delta("dyST"), _delta("OPtail"), _completed(_usage())],
        captured,
    )

    result = await _complete(service, [{"role": "user", "content": "q"}], stop=["STOP"])

    completion = result.unwrap()
    assert completion.content == "body"
    assert completion.finish_reason == "stop"


# ── INV-OR-5: finish reason mapping ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_responses_incomplete_event_maps_to_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service()
    captured: dict[str, object] = {}
    _patch_stream(monkeypatch, [_delta("partial"), _incomplete()], captured)

    result = await _complete(service, [{"role": "user", "content": "q"}])

    completion = result.unwrap()
    assert completion.content == "partial"
    assert completion.finish_reason == "length"


@pytest.mark.asyncio
async def test_responses_failed_event_returns_typed_response_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service()
    captured: dict[str, object] = {}
    _patch_stream(monkeypatch, [_failed("upstream rejected output")], captured)

    result = await _complete(service, [{"role": "user", "content": "q"}])

    error = result.failure()
    assert error.category is ProviderErrorCategory.RESPONSE
    assert error.code is ProviderErrorCode.INVALID_RESPONSE
    assert error.location == "LiteLLMService.complete"


# ── INV-OR-6: usage from completed event ────────────────────────────────────


@pytest.mark.asyncio
async def test_responses_usage_from_completed_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service()
    captured: dict[str, object] = {}
    _patch_stream(monkeypatch, [_delta("hi"), _completed(_usage())], captured)

    result = await _complete(service, [{"role": "user", "content": "q"}])

    metrics = result.unwrap().usage
    assert metrics.input_tokens == 11
    assert metrics.output_tokens == 7
    assert metrics.cached_input_tokens == 4
    assert metrics.uncached_input_tokens == 7
    assert metrics.cache_hit_rate == 4 / 11


# ── INV-OR-7: stop merge (model args + call) ────────────────────────────────


@pytest.mark.asyncio
async def test_responses_merges_model_and_call_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service(model_args={"stop": ["<END>"]})
    captured: dict[str, object] = {}
    _patch_stream(monkeypatch, [_delta("body"), _completed(_usage())], captured)

    await _complete(service, [{"role": "user", "content": "q"}], stop=["STOP", "<END>"])

    assert captured["stop"] == ["<END>", "STOP"]


@pytest.mark.asyncio
async def test_an_empty_stop_string_leaves_the_other_stops_in_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service(model_args={"stop": ""})
    captured: dict[str, object] = {}
    _patch_stream(
        monkeypatch, [_delta("body STOP rest"), _completed(_usage())], captured
    )

    result = await _complete(
        service, [{"role": "user", "content": "q"}], stop=["", "STOP"]
    )

    assert captured["stop"] == ["STOP"]
    completion = result.unwrap()
    assert (completion.content, completion.finish_reason) == ("body ", "stop")


# ── INV-OR-8: non-streaming fallback ────────────────────────────────────────


@pytest.mark.asyncio
async def test_responses_non_streaming_returns_complete_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service(stream=False)
    captured: dict[str, object] = {}

    async def _fake_aresponses(**kwargs: object) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(
            output=[SimpleNamespace(content=[SimpleNamespace(text="hello world")])],
            status="completed",
            usage=_usage(),
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses", _fake_aresponses
    )

    result = await _complete(service, [{"role": "user", "content": "q"}])

    completion = result.unwrap()
    assert completion.content == "hello world"
    assert completion.finish_reason == "stop"


# ── INV-OR-12: non-responses provider still uses chat completions ───────────


@pytest.mark.asyncio
async def test_openai_provider_uses_chat_completions_not_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="chat-model",
        models={
            "chat-model": ModelConfig(model_name="gpt-4.1", provider="openai"),
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "chat-model")

    async def _chat_stream() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="hi"), finish_reason="stop"
                )
            ],
            usage=None,
        )

    async def _fake_acompletion(**kwargs: object) -> object:
        return ChatSdkStream(_chat_stream())

    async def _fail_aresponses(**kwargs: object) -> object:
        raise AssertionError("responses path must not run for provider=openai")

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion", _fake_acompletion
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses", _fail_aresponses
    )

    result = await _complete(service, [{"role": "user", "content": "q"}])

    assert result.unwrap().content == "hi"
