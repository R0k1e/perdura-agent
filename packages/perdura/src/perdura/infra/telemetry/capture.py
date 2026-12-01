"""Instance-scoped lifecycle for local trace capture.

Owns the one place where the Instance's tracing switch, the
instance trace database location, the OpenTelemetry provider, and the read
store are tied together. Tracing is an aspect: when capture is disabled and no
external exporter is configured, nothing is installed and the runtime behaves
exactly as it does without this module.

The OpenTelemetry tracer provider is process-global and installed once, so a
process that opens several Instances captures spans for the first one only.
That matches production, where one process serves one Instance; the read store
is still opened per Instance, so each one reads its own trace database.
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
from perdura.infra.telemetry.trace_store import (
    TRACE_DATABASE_NAME,
    KernelTraceStore,
)
from perdura.kernel.execution.profile_config import OTelConfig


def resolve_trace_database_path(instance_dir: Path) -> Path:
    """Return the instance-owned trace database location.

    Observation databases live as direct children of the instance root: the
    storage generation gate admits them only at that depth.
    """
    return instance_dir / TRACE_DATABASE_NAME


@asynccontextmanager
async def open_trace_capture(
    *,
    otel: OTelConfig,
    tracing: TracingCaptureRuntimeConfig,
    instance_dir: Path,
    capture_binding: BindableLocalTraceCapture | None = None,
) -> AsyncIterator[KernelTraceStore | None]:
    """Install tracing for the process and yield the trace read store.

    Yields None when local capture is disabled: there is then no trace database
    to read and the dashboard trace surface reports an empty result rather than
    reading a database this runtime never writes.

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
    if not tracing.trace_enabled:
        setup_otel(otel)
        yield None
        return
    db_path = resolve_trace_database_path(instance_dir)
    store = KernelTraceStore(db_path)
    capture = (
        LocalTraceCapture.evaluation_preset(db_path, tracing.retention_max_traces)
        if tracing.evaluation_preset
        else LocalTraceCapture(
            db_path=db_path,
            retention_max_traces=tracing.retention_max_traces,
        )
    )
    if capture_binding is not None:
        capture_binding.bind(capture)
    provider = setup_otel(otel, capture=capture)
    # Open the store regardless of who owns the tracer: the trace surface must
    # read a real database rather than fail on a missing file.
    await store.open()
    if provider is None:
        logger.warning(
            "open_trace_capture: trace capture is enabled but this process "
            "already installed a tracer provider, so spans raised here are not "
            "written to this Instance; instance_dir={} db_path={}",
            instance_dir,
            db_path,
        )
    try:
        yield store
    finally:
        with CancelScope(shield=True):
            await _shutdown_provider(provider)
            await store.close()


async def _shutdown_provider(provider: TracerProvider | None) -> None:
    if provider is None:
        return
    await to_thread.run_sync(provider.shutdown)


__all__ = [
    "open_trace_capture",
    "resolve_trace_database_path",
]
