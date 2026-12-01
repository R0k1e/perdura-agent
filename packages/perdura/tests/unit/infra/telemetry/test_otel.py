from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import ProxyTracerProvider, Tracer
from perdura.infra.telemetry.otel import (
    BindableLocalTraceCapture,
    LocalTraceCapture,
    extract_trace_context,
    inject_trace_context,
    setup_otel,
)
from perdura.kernel.execution.profile_config import OTelConfig, OTelExporterType


@pytest.fixture()
def span_recorder() -> Generator[tuple[InMemorySpanExporter, Tracer]]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    with patch.object(trace, "get_tracer", return_value=tracer):
        yield exporter, tracer
    provider.shutdown()


def _span_named(exporter: InMemorySpanExporter, name: str) -> ReadableSpan:
    return next(span for span in exporter.get_finished_spans() if span.name == name)


def test_setup_otel_installs_nothing_when_no_export_is_requested() -> None:
    with (
        patch(
            "perdura.infra.telemetry.otel.trace.get_tracer_provider",
            return_value=ProxyTracerProvider(),
        ),
        patch("perdura.infra.telemetry.otel.trace.set_tracer_provider"),
    ):
        assert setup_otel(OTelConfig()) is None


def test_setup_otel_installs_one_process_provider() -> None:
    installed_provider = TracerProvider()
    config = OTelConfig(exporter_type=OTelExporterType.CONSOLE)
    with (
        patch(
            "perdura.infra.telemetry.otel.trace.get_tracer_provider",
            side_effect=(ProxyTracerProvider(), installed_provider),
        ),
        patch("perdura.infra.telemetry.otel.trace.set_tracer_provider"),
    ):
        assert setup_otel(config) is not None
        assert setup_otel(config) is None


def test_setup_otel_builds_configured_otlp_exporter_once() -> None:
    installed_provider = TracerProvider()
    config = OTelConfig(
        service_name="sentinel-service",
        exporter_type=OTelExporterType.OTLP,
        endpoint="http://collector.invalid:4317",
    )
    with (
        patch(
            "perdura.infra.telemetry.otel.trace.get_tracer_provider",
            side_effect=(ProxyTracerProvider(), installed_provider),
        ),
        patch("perdura.infra.telemetry.otel.trace.set_tracer_provider"),
        patch("perdura.infra.telemetry.otel.OTLPSpanExporter") as exporter,
    ):
        setup_otel(config)
        setup_otel(config)

    exporter.assert_called_once_with(
        endpoint="http://collector.invalid:4317",
        insecure=True,
    )


def test_traceparent_roundtrip_preserves_remote_parent(
    span_recorder: tuple[InMemorySpanExporter, Tracer],
) -> None:
    exporter, tracer = span_recorder

    with tracer.start_as_current_span("telemetry.host"):
        traceparent = inject_trace_context()

    assert traceparent is not None
    extracted_context = extract_trace_context(traceparent)
    with tracer.start_as_current_span(
        "telemetry.sandbox",
        context=extracted_context,
    ):
        pass

    host_span = _span_named(exporter, "telemetry.host")
    sandbox_span = _span_named(exporter, "telemetry.sandbox")
    assert sandbox_span.parent is not None
    assert sandbox_span.parent.trace_id == host_span.context.trace_id
    assert sandbox_span.parent.span_id == host_span.context.span_id


# LLM-CAPTURE-AUTH-001 / ordinary default construction stays off.
def test_local_trace_capture_defaults_completion_content_capture_off(
    tmp_path: Path,
) -> None:
    capture = LocalTraceCapture(db_path=tmp_path / "traces.db", retention_max_traces=50)
    assert capture.capture_completion_content is False
    assert capture.completion_content_char_limit == 8000


# EVAL-PRESET-SCENARIO-001: the named preset flips exactly one field.
def test_evaluation_preset_enables_completion_content_only(tmp_path: Path) -> None:
    db_path = tmp_path / "traces.db"
    ordinary = LocalTraceCapture(db_path=db_path, retention_max_traces=50)
    preset = LocalTraceCapture.evaluation_preset(db_path, 50)

    assert preset.capture_completion_content is True
    assert preset.completion_content_char_limit == 8000
    assert preset.db_path == ordinary.db_path
    assert preset.retention_max_traces == ordinary.retention_max_traces


# EVAL-PRESET-SCENARIO-002: not selecting the preset matches today's default.
def test_ordinary_construction_without_the_preset_matches_todays_default(
    tmp_path: Path,
) -> None:
    ordinary = LocalTraceCapture(
        db_path=tmp_path / "traces.db", retention_max_traces=50
    )
    assert ordinary.capture_completion_content is False


# EVAL-PRESET-SCENARIO-003: an explicit override is honored, not reset by the preset.
def test_evaluation_preset_honors_an_explicit_char_limit_override(
    tmp_path: Path,
) -> None:
    preset = LocalTraceCapture.evaluation_preset(
        tmp_path / "traces.db",
        50,
        completion_content_char_limit=4000,
    )
    assert preset.capture_completion_content is True
    assert preset.completion_content_char_limit == 4000


# --- BindableLocalTraceCapture: the LLMRegistry.get() wiring seam ---
# (perdura.infra.runtime.inference.registry.LLMRegistry is constructed before
# TracingCaptureRuntimeConfig is readable, so it is threaded this live
# indirection instead of a resolved LocalTraceCapture; see
# perdura.infra.telemetry.capture.open_trace_capture and
# perdura.bootstrap.application_host.)


def test_bindable_capture_behaves_like_disabled_before_bind() -> None:
    binding = BindableLocalTraceCapture()
    assert binding.capture_completion_content is False
    assert binding.completion_content_char_limit == 8000


def test_bindable_capture_reads_through_to_the_bound_target(tmp_path: Path) -> None:
    binding = BindableLocalTraceCapture()
    binding.bind(
        LocalTraceCapture(
            db_path=tmp_path / "traces.db",
            retention_max_traces=50,
            capture_completion_content=True,
            completion_content_char_limit=4000,
        )
    )

    assert binding.capture_completion_content is True
    assert binding.completion_content_char_limit == 4000


def test_bindable_capture_rejects_a_second_bind(tmp_path: Path) -> None:
    binding = BindableLocalTraceCapture()
    binding.bind(LocalTraceCapture(db_path=tmp_path / "a.db", retention_max_traces=50))

    with pytest.raises(ValueError, match="already bound"):
        binding.bind(
            LocalTraceCapture(db_path=tmp_path / "b.db", retention_max_traces=50)
        )
