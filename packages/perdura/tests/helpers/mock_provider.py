from __future__ import annotations

from collections.abc import AsyncIterator, Sequence

import anyio
from opentelemetry.trace import Tracer
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.ownership import INSTANCE_CONTRIBUTION_OWNER
from perdura.abi.plugin.provider import (
    ILLMService,
    LLMMessage,
    ModelCompletion,
    ModelToolCall,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderSpec,
    UsageMetrics,
)
from perdura.app.plugin_host.provider_registry import (
    ProviderRegistry,
)
from perdura.primitive.identities import ContextId, RunId, StepId
from returns.result import Failure, Result, Success

MOCK_LLM_PROVIDER = "mock-llm"
DEFAULT_RESPONSE_SUMMARY = "Executing the requested step."
DEFAULT_RESPONSE_CODE = "await suspend()"


class ChatSdkStream[T]:
    """Request-owned SDK wrapper over provider chunks, with transport cleanup."""

    def __init__(self, source: AsyncIterator[T]) -> None:
        self.completion_stream = source

    def __aiter__(self) -> AsyncIterator[T]:
        return self

    async def __anext__(self) -> T:
        return await anext(self.completion_stream)

    async def aclose(self) -> None:
        close = getattr(self.completion_stream, "aclose", None)
        if callable(close):
            await close()


def execute_python_completion(
    summary: str,
    code: str,
    *,
    usage: UsageMetrics | None = None,
    call_id: str = "call-1",
    finish_reason: str = "tool_calls",
) -> ModelCompletion:
    """One ModelCompletion that is a native execute_python call."""

    return ModelCompletion(
        content=summary,
        usage=usage or UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        finish_reason=finish_reason,
        tool_calls=(
            ModelToolCall(
                call_id=call_id,
                name="execute_python",
                arguments={"code": code},
            ),
        ),
    )


class MockLLMService(ILLMService):
    """Stable LLM stub that returns one configured code block."""

    def __init__(self, config: ProviderInferenceConfig, model_name: str) -> None:
        self._config = config
        self._model_name = model_name

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        model_name: str,
        temperature: float = 0.0,
        request_kwargs: dict[str, object] | None = None,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
    ) -> Result[ModelCompletion, ProviderError]:
        del (
            messages,
            deadline,
            stream_idle_timeout_seconds,
            model_name,
            temperature,
            context_id,
            run_id,
            step_id,
        )
        kwargs = request_kwargs or {}
        model_config = self._config.models.get(self._model_name)
        if model_config is None:
            return Failure(
                ProviderError(
                    category=ProviderErrorCategory.CONFIGURATION,
                    code=ProviderErrorCode.INVALID_CONFIGURATION,
                    summary="Mock Provider configured model is missing",
                    location="MockLLMService.complete",
                    context={"model_name": self._model_name},
                )
            )
        delay_ms = _int_arg(model_config.args.get("delay_ms"), default=0)
        if delay_ms > 0:
            await anyio.sleep(delay_ms / 1000.0)
        custom_text = model_config.args.get("response_text")
        response_text = _string_arg(
            custom_text,
            default=DEFAULT_RESPONSE_SUMMARY,
        )
        stop_sequences = _string_sequence(kwargs.get("stop"))
        rendered_text = _apply_stop_sequences(response_text, stop_sequences)
        if not rendered_text:
            return Failure(
                ProviderError(
                    category=ProviderErrorCategory.RESPONSE,
                    code=ProviderErrorCode.INVALID_RESPONSE,
                    summary="Mock Provider completion is empty after stop truncation",
                    location="MockLLMService.complete",
                    context={"model_name": self._model_name},
                )
            )
        native_code = _string_arg(
            model_config.args.get("response_code"),
            default=DEFAULT_RESPONSE_CODE,
        )
        emit_native_call = custom_text is None and not stop_sequences
        finish_reason = (
            "stop"
            if stop_sequences
            else _string_arg(
                model_config.args.get("finish_reason"),
                default="tool_calls" if emit_native_call else "stop",
            )
        )
        usage = UsageMetrics(
            input_tokens=_int_arg(model_config.args.get("input_tokens"), default=12),
            cached_input_tokens=_int_arg(
                model_config.args.get("cached_input_tokens"),
                default=0,
            ),
            output_tokens=_int_arg(model_config.args.get("output_tokens"), default=6),
            total_tokens=_int_arg(model_config.args.get("total_tokens"), default=18),
            total_cost=_float_arg(model_config.args.get("total_cost"), default=0.0),
        )
        return Success(
            ModelCompletion(
                content=rendered_text,
                usage=usage,
                finish_reason=finish_reason,
                tool_calls=(
                    (
                        ModelToolCall(
                            call_id="mock-call-1",
                            name="execute_python",
                            arguments={"code": native_code},
                        ),
                    )
                    if emit_native_call
                    else ()
                ),
            )
        )


def register_test_mock_provider(registry: ProviderRegistry) -> None:
    registry.register(
        ProviderSpec(
            name="test_mock_provider",
            provider_names=(MOCK_LLM_PROVIDER,),
            description="Deterministic mock inference provider for tests and CI.",
            factory=_build_mock_service,
        ),
        owner="instance:instance:test_mock_provider:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )


def _build_mock_service(
    config: ProviderInferenceConfig,
    model_name: str,
    tracer: Tracer | None = None,
) -> ILLMService:
    # `ProviderServiceFactory` (perdura.abi.plugin.provider) is a two-argument
    # callable -- `LLMRegistry.get()` invokes `spec.factory(provider_config,
    # name)` with no tracer -- so `tracer` must default rather than be
    # required; nothing in this test helper reads it.
    del tracer
    return MockLLMService(config, model_name)


def _string_arg(value: object, *, default: str) -> str:
    if isinstance(value, str) and value.strip():
        return value
    return default


def _int_arg(value: object, *, default: int) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip():
        return int(value)
    return default


def _float_arg(value: object, *, default: float) -> float:
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str) and value.strip():
        return float(value)
    return default


def _string_sequence(value: object) -> tuple[str, ...]:
    if isinstance(value, list | tuple):
        result: list[str] = []
        for item in value:
            if isinstance(item, str) and item:
                result.append(item)
        return tuple(result)
    if isinstance(value, str) and value:
        return (value,)
    return ()


def _apply_stop_sequences(content: str, stop_sequences: tuple[str, ...]) -> str:
    if not stop_sequences:
        return content
    cutoff: int | None = None
    for sequence in stop_sequences:
        index = content.find(sequence)
        if index < 0:
            continue
        if cutoff is None or index < cutoff:
            cutoff = index
    if cutoff is None:
        return content
    return content[:cutoff]


__all__ = [
    "DEFAULT_RESPONSE_CODE",
    "DEFAULT_RESPONSE_SUMMARY",
    "MOCK_LLM_PROVIDER",
    "MockLLMService",
    "ScriptedLLMService",
    "execute_python_completion",
    "register_test_mock_provider",
]


class ScriptedLLMService:
    """Deterministic single-call transport used by retry tests."""

    def __init__(self, results: list[Result[ModelCompletion, ProviderError]]) -> None:
        self.results = results
        self.calls = 0
        self.request_kwargs: list[dict[str, object]] = []

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        model_name: str,
        temperature: float = 0.0,
        request_kwargs: dict[str, object] | None = None,
    ) -> Result[ModelCompletion, ProviderError]:
        del messages, deadline, stream_idle_timeout_seconds, model_name, temperature
        self.calls += 1
        self.request_kwargs.append(dict(request_kwargs or {}))
        return self.results.pop(0)
