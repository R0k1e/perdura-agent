"""Behavior tests for local trace capture wiring.

Exercises the real path a runtime span takes: tracer provider construction
from configuration, export through the SQLite exporter, and read-back through
the trace store. The global tracer provider is never installed here, so these
tests observe the wiring decision rather than process-global state.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from opentelemetry.trace import StatusCode
from perdura.abi.runtime_diagnostics import TracingCaptureRuntimeConfig
from perdura.infra.persistence.instance.generation_gate import (
    inspect_instance_store_generation,
)
from perdura.infra.telemetry import capture as capture_module
from perdura.infra.telemetry.capture import (
    open_trace_capture,
    resolve_trace_database_path,
)
from perdura.infra.telemetry.otel import (
    BindableLocalTraceCapture,
    LocalTraceCapture,
    build_tracer_provider,
)
from perdura.infra.telemetry.trace_store import KernelTraceStore
from perdura.kernel.execution.profile_config import OTelConfig, OTelExporterType
from perdura.primitive.identities import ContextId

CAPTURE_OFF = OTelConfig(exporter_type=OTelExporterType.NONE)


def _capture(db_path: Path, *, retention: int = 50) -> LocalTraceCapture:
    return LocalTraceCapture(db_path=db_path, retention_max_traces=retention)


def _emit_trace(
    provider,
    *,
    root_name: str,
    context_id: str,
    run_id: str,
    child_names: tuple[str, ...] = (),
    failed: bool = False,
) -> None:
    tracer = provider.get_tracer("capture-test")
    identity = {"perdura.context_id": context_id, "perdura.run_id": run_id}
    with tracer.start_as_current_span(root_name, attributes=identity) as root:
        for child_name in child_names:
            with tracer.start_as_current_span(child_name, attributes=identity):
                pass
        if failed:
            root.set_status(StatusCode.ERROR, description="step failed")


def test_no_provider_is_built_when_nothing_consumes_spans(tmp_path: Path) -> None:
    assert build_tracer_provider(CAPTURE_OFF, None) is None


def test_provider_is_built_for_local_capture_alone(tmp_path: Path) -> None:
    provider = build_tracer_provider(CAPTURE_OFF, _capture(tmp_path / "traces.db"))
    assert provider is not None
    provider.shutdown()


def test_external_export_and_local_capture_are_independent(tmp_path: Path) -> None:
    console_only = build_tracer_provider(
        OTelConfig(exporter_type=OTelExporterType.CONSOLE), None
    )
    assert console_only is not None
    console_only.shutdown()

    both = build_tracer_provider(
        OTelConfig(exporter_type=OTelExporterType.CONSOLE),
        _capture(tmp_path / "traces.db"),
    )
    assert both is not None
    both.shutdown()


@pytest.mark.asyncio
async def test_captured_span_tree_is_readable_with_identity(tmp_path: Path) -> None:
    db_path = tmp_path / "traces.db"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(db_path))
    assert provider is not None
    _emit_trace(
        provider,
        root_name="step",
        context_id="context-a",
        run_id="run-a",
        child_names=("llm.complete", "sandbox.syscall"),
    )
    provider.shutdown()

    store = KernelTraceStore(db_path)
    try:
        summaries = await store.list_recent_traces()
        assert len(summaries) == 1
        assert summaries[0].root_name == "step"
        assert summaries[0].context_id == "context-a"
        assert summaries[0].run_id == "run-a"
        assert summaries[0].span_count == 3

        spans = await store.get_trace_spans(summaries[0].trace_id)
        assert [span.name for span in spans] == [
            "step",
            "llm.complete",
            "sandbox.syscall",
        ]
        root = spans[0]
        assert root.parent_span_id is None
        assert all(span.parent_span_id == root.span_id for span in spans[1:])
        assert all(span.context_id == "context-a" for span in spans)
        assert all(span.duration_ns >= 0 for span in spans)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_failed_root_span_is_persisted_with_error_status(tmp_path: Path) -> None:
    db_path = tmp_path / "traces.db"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(db_path))
    assert provider is not None
    _emit_trace(
        provider,
        root_name="step",
        context_id="context-a",
        run_id="run-a",
        failed=True,
    )
    provider.shutdown()

    store = KernelTraceStore(db_path)
    try:
        summaries = await store.list_recent_traces()
        assert summaries[0].status == StatusCode.ERROR.name
        spans = await store.get_trace_spans(summaries[0].trace_id)
        assert spans[0].status_message == "step failed"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_recent_traces_filter_by_context(tmp_path: Path) -> None:
    db_path = tmp_path / "traces.db"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(db_path))
    assert provider is not None
    _emit_trace(provider, root_name="step", context_id="context-a", run_id="run-a")
    _emit_trace(provider, root_name="step", context_id="context-b", run_id="run-b")
    provider.shutdown()

    store = KernelTraceStore(db_path)
    try:
        assert len(await store.list_recent_traces()) == 2
        only_a = await store.list_recent_traces(context_id=ContextId("context-a"))
        assert [summary.context_id for summary in only_a] == ["context-a"]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_retention_keeps_only_the_newest_traces(tmp_path: Path) -> None:
    db_path = tmp_path / "traces.db"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(db_path, retention=3))
    assert provider is not None
    for index in range(6):
        _emit_trace(
            provider,
            root_name=f"step-{index}",
            context_id="context-a",
            run_id="run-a",
        )
        provider.force_flush()
    provider.shutdown()

    store = KernelTraceStore(db_path)
    try:
        summaries = await store.list_recent_traces()
        assert len(summaries) == 3
        assert [summary.root_name for summary in summaries] == [
            "step-5",
            "step-4",
            "step-3",
        ]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_unknown_trace_id_reads_as_empty(tmp_path: Path) -> None:
    store = KernelTraceStore(tmp_path / "traces.db")
    try:
        assert await store.get_trace_spans("0" * 32) == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_disabled_capture_creates_no_database(tmp_path: Path) -> None:
    async with open_trace_capture(
        otel=CAPTURE_OFF,
        tracing=TracingCaptureRuntimeConfig(
            trace_enabled=False, retention_max_traces=500, evaluation_preset=False
        ),
        instance_dir=tmp_path,
    ) as store:
        assert store is None
    assert not resolve_trace_database_path(tmp_path).exists()


@pytest.mark.asyncio
async def test_enabled_capture_yields_a_readable_store(tmp_path: Path) -> None:
    async with open_trace_capture(
        otel=CAPTURE_OFF,
        tracing=TracingCaptureRuntimeConfig(
            trace_enabled=True, retention_max_traces=500, evaluation_preset=False
        ),
        instance_dir=tmp_path,
    ) as store:
        assert store is not None
        assert await store.list_recent_traces() == []
    assert resolve_trace_database_path(tmp_path).exists()


def _recording_setup_otel(
    monkeypatch: pytest.MonkeyPatch, seen: dict[str, LocalTraceCapture]
) -> None:
    real_setup_otel = capture_module.setup_otel

    def _recorder(config, *, capture=None):
        if capture is not None:
            seen["capture"] = capture
        return real_setup_otel(config, capture=capture)

    monkeypatch.setattr(capture_module, "setup_otel", _recorder)


# EVAL-PRESET-SCENARIO-001/002 threaded through the production selection site:
# TracingCaptureRuntimeConfig.evaluation_preset selects
# LocalTraceCapture.evaluation_preset() at the one place LocalTraceCapture is
# built for a live Instance.
@pytest.mark.asyncio
async def test_evaluation_preset_selects_the_completion_capturing_preset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, LocalTraceCapture] = {}
    _recording_setup_otel(monkeypatch, seen)

    async with open_trace_capture(
        otel=CAPTURE_OFF,
        tracing=TracingCaptureRuntimeConfig(
            trace_enabled=True, evaluation_preset=True, retention_max_traces=500
        ),
        instance_dir=tmp_path,
    ):
        pass

    assert seen["capture"].capture_completion_content is True
    assert seen["capture"].completion_content_char_limit == 8000


@pytest.mark.asyncio
async def test_without_evaluation_preset_the_ordinary_default_is_selected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, LocalTraceCapture] = {}
    _recording_setup_otel(monkeypatch, seen)

    async with open_trace_capture(
        otel=CAPTURE_OFF,
        tracing=TracingCaptureRuntimeConfig(
            trace_enabled=True, evaluation_preset=False, retention_max_traces=500
        ),
        instance_dir=tmp_path,
    ):
        pass

    assert seen["capture"].capture_completion_content is False


# --- capture_binding: the LLMRegistry.get() wiring seam ---
# open_trace_capture is the one place a live Instance resolves
# LocalTraceCapture; a caller may pass a BindableLocalTraceCapture (already
# threaded, unbound, into LLMRegistry before this function ever runs -- see
# perdura.bootstrap.application_host) to have it resolved as a side effect of
# this call, without a second construction site.


@pytest.mark.asyncio
async def test_capture_binding_is_bound_to_the_resolved_capture(
    tmp_path: Path,
) -> None:
    binding = BindableLocalTraceCapture()
    async with open_trace_capture(
        otel=CAPTURE_OFF,
        tracing=TracingCaptureRuntimeConfig(
            trace_enabled=True, evaluation_preset=True, retention_max_traces=500
        ),
        instance_dir=tmp_path,
        capture_binding=binding,
    ):
        assert binding.capture_completion_content is True
        assert binding.completion_content_char_limit == 8000


@pytest.mark.asyncio
async def test_capture_binding_is_left_unbound_when_trace_capture_is_disabled(
    tmp_path: Path,
) -> None:
    binding = BindableLocalTraceCapture()
    async with open_trace_capture(
        otel=CAPTURE_OFF,
        tracing=TracingCaptureRuntimeConfig(
            trace_enabled=False, retention_max_traces=500, evaluation_preset=False
        ),
        instance_dir=tmp_path,
        capture_binding=binding,
    ):
        # Matches this function's own early return for disabled capture:
        # nothing downstream should read capture_completion_content=True
        # while local capture itself is off.
        assert binding.capture_completion_content is False


@pytest.mark.asyncio
async def test_written_trace_database_is_admitted_by_the_storage_gate(
    tmp_path: Path,
) -> None:
    # The instance storage generation gate rejects SQLite files it does not
    # recognise, and admits observation databases only as direct children of
    # the instance root: a misplaced trace database fails instance startup.
    instance_root = tmp_path / "instance"
    instance_root.mkdir()
    async with open_trace_capture(
        otel=CAPTURE_OFF,
        tracing=TracingCaptureRuntimeConfig(
            trace_enabled=True, retention_max_traces=500, evaluation_preset=False
        ),
        instance_dir=instance_root,
    ) as store:
        assert store is not None

    inspection = await inspect_instance_store_generation(instance_root)
    assert inspection.diagnostics == ()


@pytest.mark.asyncio
async def test_list_limit_must_be_positive(tmp_path: Path) -> None:
    store = KernelTraceStore(tmp_path / "traces.db")
    try:
        with pytest.raises(ValueError, match="limit must be >= 1"):
            await store.list_recent_traces(0)
    finally:
        await store.close()
