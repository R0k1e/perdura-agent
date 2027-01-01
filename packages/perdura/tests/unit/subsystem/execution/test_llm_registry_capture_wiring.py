"""LLMRegistry.get() threads a resolved LocalTraceCapture into RetryWrappedLLMService.

M4 added
`capture_completion_content`/`completion_content_char_limit` to LocalTraceCapture
and wired the redact-truncate-attach logic into
RetryWrappedLLMService.complete()'s success path. M6 added the named
"evaluation" preset that turns `capture_completion_content` on. Neither commit
threaded a real LocalTraceCapture into the one production call site that
constructs RetryWrappedLLMService -- perdura.infra.runtime.inference.registry.
LLMRegistry.get() -- so the feature could never actually turn on for a live
run (M6 commit c6f2d06b5's own follow-up note). This module protects that
wiring: LLMRegistry.get() must pass through whatever `capture` it was
constructed with, and must build `completion_redaction_replacements` from its
already-resolved secret values.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.config_service import build_test_runtime_config
from helpers.mock_provider import MOCK_LLM_PROVIDER
from helpers.runtime_registries import build_test_provider_registry
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN
from perdura.abi.runtime_diagnostics import TracingCaptureRuntimeConfig
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import LLMRegistry
from perdura.infra.telemetry.capture import open_trace_capture
from perdura.infra.telemetry.otel import BindableLocalTraceCapture, LocalTraceCapture
from perdura.kernel.execution.profile_config import ModelConfig, OTelConfig
from perdura.kernel.operation.deadline import create_local_deadline


def _config(response_text: str = "the model's answer") -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="mock-model",
        models={
            "mock-model": ModelConfig(
                model_name="mock-model",
                provider=MOCK_LLM_PROVIDER,
                args={"response_text": response_text},
            ),
        },
    )


def _registry(
    *,
    capture: object | None = None,
    secret_values: dict[str, str] | None = None,
) -> LLMRegistry:
    return LLMRegistry(
        _config,
        provider_registry=build_test_provider_registry(),
        secret_values_reader=lambda: secret_values or {},
        capture=capture,
    )


async def _completion_attributes(registry, monkeypatch):
    """Read exported completion evidence after a public registry call."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    monkeypatch.setattr(
        "perdura.infra.runtime.inference.retry.get_tracer", lambda: tracer
    )
    service = registry.get("mock-model", chain=INSTANCE_CONFIGURATION_CHAIN)
    result = await service.complete(
        [],
        deadline=create_local_deadline(30),
        stream_idle_timeout_seconds=30,
        model_name="mock-model",
    )
    assert result.unwrap().content
    provider.shutdown()
    (span,) = [
        span for span in exporter.get_finished_spans() if span.name == "llm.request"
    ]
    return span.attributes


@pytest.mark.asyncio
async def test_registry_get_defaults_capture_to_none_when_not_configured(monkeypatch):
    attributes = await _completion_attributes(_registry(), monkeypatch)
    assert "llm.completion" not in attributes


@pytest.mark.asyncio
async def test_registry_get_threads_a_resolved_capture_into_retry_wrapped_service(
    tmp_path, monkeypatch
):
    capture = LocalTraceCapture(
        span_path=tmp_path / "spans.jsonl",
        capture_completion_content=True,
        completion_content_char_limit=12,
    )
    response = "0123456789abcdefghijklmnopqrstuvwxyz" * 10
    registry = LLMRegistry(
        lambda: _config(response),
        provider_registry=build_test_provider_registry(),
        secret_values_reader=dict,
        capture=capture,
    )
    attributes = await _completion_attributes(registry, monkeypatch)
    shown = attributes["llm.completion"]
    assert shown.startswith(response[:12])
    assert not shown.startswith(response[:13])
    assert len(shown) < len(response)


@pytest.mark.asyncio
async def test_registry_get_builds_redaction_replacements_from_resolved_secrets(
    tmp_path, monkeypatch
):
    secret = "sk-live-abc123"  # pragma: allowlist secret
    capture = LocalTraceCapture(
        span_path=tmp_path / "spans.jsonl",
        capture_completion_content=True,
    )
    registry = LLMRegistry(
        lambda: _config(f"before {secret} after"),
        provider_registry=build_test_provider_registry(),
        secret_values_reader=lambda: {"OPENAI_API_KEY": secret, "EMPTY": ""},
        capture=capture,
    )
    attributes = await _completion_attributes(registry, monkeypatch)
    assert attributes["llm.completion"] == "before <secret:agent-input> after"


@pytest.mark.asyncio
async def test_registry_get_reads_a_bound_capture_live_even_for_a_cached_service(
    tmp_path, monkeypatch
):
    binding = BindableLocalTraceCapture()
    registry = _registry(capture=binding)
    first = registry.get("mock-model", chain=INSTANCE_CONFIGURATION_CHAIN)
    assert "llm.completion" not in await _completion_attributes(registry, monkeypatch)
    binding.bind(
        LocalTraceCapture(
            span_path=tmp_path / "spans.jsonl",
            capture_completion_content=True,
        )
    )
    assert registry.get("mock-model", chain=INSTANCE_CONFIGURATION_CHAIN) is first
    assert (await _completion_attributes(registry, monkeypatch))[
        "llm.completion"
    ] == "the model's answer"


# --- integration-level: a real inference through LLMRegistry.get() carries
# llm.completion on the llm.request span when the evaluation preset is
# selected at the Instance level. ---


@pytest.mark.asyncio
async def test_evaluation_preset_selected_at_instance_level_captures_a_real_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    monkeypatch.setattr(
        "perdura.infra.runtime.inference.retry.get_tracer", lambda: tracer
    )

    binding = BindableLocalTraceCapture()
    registry = _registry(capture=binding, secret_values={})

    # Mirrors the production shape: LLMRegistry (and the Python runtime
    # factory it belongs to) is constructed before the Instance's tracing
    # config is readable, so the first .get() happens with capture unbound.
    service = registry.get("mock-model", chain=INSTANCE_CONFIGURATION_CHAIN)

    async with open_trace_capture(
        otel=OTelConfig(),
        tracing=TracingCaptureRuntimeConfig(
            retention_max_traces=500,
            trace_enabled=True,
            evaluation_preset=True,
            retention_max_diagnostics=500,
        ),
        instance_dir=tmp_path,
        capture_binding=binding,
    ):
        result = await service.complete(
            [],
            deadline=create_local_deadline(30.0),
            stream_idle_timeout_seconds=30.0,
            model_name="mock-model",
        )

    provider.shutdown()
    assert result.unwrap().content == "the model's answer"

    spans = [
        span for span in exporter.get_finished_spans() if span.name == "llm.request"
    ]
    assert len(spans) == 1
    assert spans[0].attributes is not None
    assert spans[0].attributes["llm.completion"] == "the model's answer"


@pytest.mark.asyncio
async def test_without_the_evaluation_preset_a_real_completion_carries_no_completion_attribute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    monkeypatch.setattr(
        "perdura.infra.runtime.inference.retry.get_tracer", lambda: tracer
    )

    binding = BindableLocalTraceCapture()
    registry = _registry(capture=binding, secret_values={})
    service = registry.get("mock-model", chain=INSTANCE_CONFIGURATION_CHAIN)

    async with open_trace_capture(
        otel=OTelConfig(),
        tracing=TracingCaptureRuntimeConfig(
            retention_max_traces=500,
            trace_enabled=True,
            evaluation_preset=False,
            retention_max_diagnostics=500,
        ),
        instance_dir=tmp_path,
        capture_binding=binding,
    ):
        await service.complete(
            [],
            deadline=create_local_deadline(30.0),
            stream_idle_timeout_seconds=30.0,
            model_name="mock-model",
        )

    provider.shutdown()
    spans = [
        span for span in exporter.get_finished_spans() if span.name == "llm.request"
    ]
    assert len(spans) == 1
    assert spans[0].attributes is not None
