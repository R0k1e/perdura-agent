"""Instance-scoped lifecycle for local span capture.

Owns the one place where the Instance's tracing switch, the Instance's span
file location and the OpenTelemetry provider are tied together. Tracing is an
aspect: when capture is disabled and no external exporter is configured,
nothing is installed and the runtime behaves exactly as it does without this
module.

The OpenTelemetry tracer provider is process-global and installed once, so a
process that opens several Instances captures spans for the first one only.
That matches production, where one process serves one Instance; the span
reader is still built per Instance, so each one reads its own span file.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from anyio import CancelScope, to_thread
from loguru import logger
from opentelemetry.sdk.trace import TracerProvider
from perdura.abi.runtime_diagnostics import TracingCaptureRuntimeConfig
from perdura.infra.telemetry.otel import (
    BindableLocalTraceCapture,
    LocalTraceCapture,
    setup_otel,
)
from perdura.infra.telemetry.runtime_diagnostics import LEGACY_TRACE_DATABASE_NAME
from perdura.infra.telemetry.span_file import SpanFileReader, resolve_span_file_path
from perdura.kernel.execution.profile_config import OTelConfig


@asynccontextmanager
async def open_trace_capture(
    *,
    otel: OTelConfig,
    tracing: TracingCaptureRuntimeConfig,
    instance_dir: Path,
    capture_binding: BindableLocalTraceCapture | None = None,
) -> AsyncIterator[SpanFileReader | None]:
    """Install tracing for the process and yield the span file reader.

    Yields None when local capture is disabled: there is then no span file to
    read and the dashboard trace surface reports an empty result rather than
    reading a file this runtime never writes.

    `capture_binding`, when given, is bound to the same resolved
    `LocalTraceCapture` this function builds for `setup_otel()` -- this is the
    one place a live Instance selects that value, so it is also the one place
    that resolves a `BindableLocalTraceCapture` the composition root handed to
    `LLMRegistry` before this config was readable
    (`perdura.infra.telemetry.otel.BindableLocalTraceCapture`). Left unbound when
    capture is disabled, matching this function's own early return: nothing
    downstream should read `capture_completion_content=True` while local
    capture itself is off.
    """
    legacy = instance_dir / LEGACY_TRACE_DATABASE_NAME
    if legacy.is_file():
        notice = resolve_span_file_path(instance_dir).with_name(
            "legacy-traces-notified"
        )
        try:
            notice.touch(exist_ok=False)
        except FileExistsError:
            pass
        else:
            logger.warning(
                "Previous traces remain in {}. Current traces use the local span files.",
                legacy,
            )
    if not tracing.trace_enabled:
        setup_otel(otel)
        yield None
        return
    span_path = resolve_span_file_path(instance_dir)
    capture = (
        LocalTraceCapture.evaluation_preset(
            span_path, max_traces=tracing.retention_max_traces
        )
        if tracing.evaluation_preset
        else LocalTraceCapture(
            span_path=span_path, max_traces=tracing.retention_max_traces
        )
    )
    if capture_binding is not None:
        capture_binding.bind(capture)
    provider = setup_otel(otel, capture=capture)
    if provider is None:
        logger.warning(
            "open_trace_capture: trace capture is enabled but this process "
            "already installed a tracer provider, so spans raised here are not "
            "written to this Instance; instance_dir={} span_path={}",
            instance_dir,
            span_path,
        )
    try:
        yield SpanFileReader(span_path)
    finally:
        with CancelScope(shield=True):
            await _shutdown_provider(provider)


async def _shutdown_provider(provider: TracerProvider | None) -> None:
    if provider is None:
        return
    await to_thread.run_sync(provider.shutdown)


__all__ = [
    "open_trace_capture",
]
