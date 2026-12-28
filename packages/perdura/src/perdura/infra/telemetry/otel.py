from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Protocol

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.trace import ProxyTracerProvider, Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from perdura.abi.runtime_diagnostics import DEFAULT_RETENTION_MAX_TRACES
from perdura.infra.telemetry.span_file import JsonlSpanExporter
from perdura.kernel.execution.profile_config import OTelConfig, OTelExporterType

_PROVIDER_LOCK = Lock()
_TRACER_NAME = "perdura"
_TRACE_PROPAGATOR = TraceContextTextMapPropagator()


def get_tracer() -> Tracer:
    """Return the tracer for the perdura instrumentation scope."""
    return trace.get_tracer(_TRACER_NAME)


def inject_trace_context() -> str | None:
    """Serialize the current span context as a W3C traceparent value."""
    carrier: dict[str, str] = {}
    _TRACE_PROPAGATOR.inject(carrier)
    return carrier.get("traceparent")


def extract_trace_context(traceparent: str | None) -> otel_context.Context:
    """Deserialize a W3C traceparent value into an OpenTelemetry context."""
    if not traceparent:
        return otel_context.Context()
    return _TRACE_PROPAGATOR.extract({"traceparent": traceparent})


@dataclass(frozen=True)
class LocalTraceCapture:
    """Instance-owned local span capture target for the Tracing dashboard.

    ``capture_completion_content`` and ``completion_content_char_limit`` gate
    whether ``RetryWrappedLLMService.complete()``'s success path attaches a
    redacted, size-capped completion snapshot to the ``llm.request`` span as
    the ``llm.completion`` attribute.
    Default is disabled, matching this local store's existing default-off
    posture for every other capture it governs.
    """

    span_path: Path
    max_traces: int = DEFAULT_RETENTION_MAX_TRACES
    capture_completion_content: bool = False
    completion_content_char_limit: int = 8000

    @staticmethod
    def evaluation_preset(
        span_path: Path,
        *,
        max_traces: int = DEFAULT_RETENTION_MAX_TRACES,
        completion_content_char_limit: int = 8000,
    ) -> LocalTraceCapture:
        """Named "evaluation mode" preset: capture completion content.

        Exactly one field differs from the ordinary default —
        ``capture_completion_content`` is ``True``. This is a
        plain factory, not a new persisted config type; every other field
        stays at its ordinary default unless the caller overrides it
        explicitly (e.g. a caller may still pass its own
        ``completion_content_char_limit``).
        """
        return LocalTraceCapture(
            span_path=span_path,
            max_traces=max_traces,
            capture_completion_content=True,
            completion_content_char_limit=completion_content_char_limit,
        )


class CompletionCaptureConfig(Protocol):
    """The two fields `RetryWrappedLLMService` reads to attach a completion.

    `LocalTraceCapture` satisfies this structurally without inheriting it.
    `BindableLocalTraceCapture` is the other implementation: a live indirection
    a caller can hold before the real value exists.
    """

    @property
    def capture_completion_content(self) -> bool: ...

    @property
    def completion_content_char_limit(self) -> int: ...


class BindableLocalTraceCapture:
    """A `CompletionCaptureConfig` that resolves after construction.

    The production `LLMRegistry` -- and every `RetryWrappedLLMService` it
    builds -- is constructed while binding the Instance's Python runtime
    factory, which happens before the Instance's tracing config is readable
    (`TracingCaptureRuntimeConfig` only exists once
    `_open_validated_instance_lifecycle` has yielded the opened lifecycle). A
    resumed Job can also start running, and complete an inference, in that
    same window. Passing this object instead of a resolved `LocalTraceCapture`
    means every already-built `RetryWrappedLLMService` reads whatever gets
    bound, whenever `bind()` runs, because it holds a reference to this object
    rather than a frozen snapshot -- mirroring
    `BindableRuntimeDiagnosticSink`'s "resolve later, read live" shape for the
    identical startup-ordering reason
    (`perdura.infra.telemetry.runtime_diagnostics`). Before `bind()`, every read
    behaves exactly like `capture_completion_content=False`: the same
    default-off posture the feature already has when disabled outright.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._target: LocalTraceCapture | None = None

    @property
    def capture_completion_content(self) -> bool:
        with self._lock:
            target = self._target
        return target is not None and target.capture_completion_content

    @property
    def completion_content_char_limit(self) -> int:
        with self._lock:
            target = self._target
        # Unreachable through `_attach_completion_capture` while unbound: it
        # returns before reading this whenever `capture_completion_content` is
        # False, which is always true here before `bind()`.
        return target.completion_content_char_limit if target is not None else 8000

    def bind(self, target: LocalTraceCapture) -> None:
        with self._lock:
            if self._target is not None:
                raise ValueError(
                    "BindableLocalTraceCapture.bind: target is already bound"
                )
            self._target = target


class _ContextInheritance(SpanProcessor):
    """A span under one that names its Context belongs to that Context too."""

    def on_start(
        self, span: Span, parent_context: otel_context.Context | None = None
    ) -> None:
        parent = trace.get_current_span(parent_context)
        if not isinstance(parent, ReadableSpan):
            return
        context_id = (parent.attributes or {}).get("perdura.context_id")
        if context_id is not None and "perdura.context_id" not in (
            span.attributes or {}
        ):
            span.set_attribute("perdura.context_id", context_id)


def build_tracer_provider(
    config: OTelConfig,
    capture: LocalTraceCapture | None,
) -> TracerProvider | None:
    """Build the provider for the requested exports, or None when none apply.

    Local capture and external export are independent: either, both, or
    neither may be requested. Returning None when nothing consumes spans keeps
    the global tracer a no-op proxy instead of a recording provider that
    discards every span it builds.
    """
    processors: list[SpanProcessor] = []
    if config.exporter_type is OTelExporterType.CONSOLE:
        processors.append(BatchSpanProcessor(ConsoleSpanExporter()))
    if config.exporter_type is OTelExporterType.OTLP:
        processors.append(
            BatchSpanProcessor(
                OTLPSpanExporter(
                    endpoint=config.endpoint,
                    insecure=config.endpoint.startswith("http://"),
                )
            )
        )
    if capture is not None:
        processors.append(
            BatchSpanProcessor(
                JsonlSpanExporter(capture.span_path, max_traces=capture.max_traces)
            )
        )
    if not processors:
        return None
    provider = TracerProvider(
        resource=Resource(attributes={SERVICE_NAME: config.service_name})
    )
    # First, so that every exporter sees what a span inherited.
    for processor in (_ContextInheritance(), *processors):
        provider.add_span_processor(processor)
    return provider


def setup_otel(
    config: OTelConfig,
    *,
    capture: LocalTraceCapture | None = None,
) -> TracerProvider | None:
    """Install the process tracer provider once; return it when installed."""
    with _PROVIDER_LOCK:
        if not isinstance(trace.get_tracer_provider(), ProxyTracerProvider):
            return None
        provider = build_tracer_provider(config, capture)
        if provider is None:
            return None
        trace.set_tracer_provider(provider)
        return provider
