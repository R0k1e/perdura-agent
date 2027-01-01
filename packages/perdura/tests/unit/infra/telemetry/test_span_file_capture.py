"""Behavior tests for local trace capture wiring.

Exercises the real path a runtime span takes: tracer provider construction
from configuration, export through the jsonl span file, and read-back through
the span file reader. The global tracer provider is never installed here, so these
tests observe the wiring decision rather than process-global state.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from loguru import logger
from opentelemetry.trace import StatusCode
from perdura.abi.runtime_diagnostics import TracingCaptureRuntimeConfig
from perdura.infra.persistence.instance.generation_gate import (
    inspect_instance_store_generation,
)
from perdura.infra.telemetry import capture as capture_module
from perdura.infra.telemetry.capture import open_trace_capture
from perdura.infra.telemetry.otel import (
    BindableLocalTraceCapture,
    LocalTraceCapture,
    build_tracer_provider,
)
from perdura.infra.telemetry.span_file import SpanFileReader, resolve_span_file_path
from perdura.kernel.execution.profile_config import OTelConfig, OTelExporterType
from perdura.primitive.identities import ContextId, InferenceAddress

CAPTURE_OFF = OTelConfig(exporter_type=OTelExporterType.NONE)


def _capture(span_path: Path, *, max_traces: int = 500) -> LocalTraceCapture:
    return LocalTraceCapture(span_path=span_path, max_traces=max_traces)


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
    provider = build_tracer_provider(CAPTURE_OFF, _capture(tmp_path / "spans.jsonl"))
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
        _capture(tmp_path / "spans.jsonl"),
    )
    assert both is not None
    both.shutdown()


@pytest.mark.asyncio
async def test_captured_span_tree_is_readable_with_identity(tmp_path: Path) -> None:
    span_path = tmp_path / "spans.jsonl"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(span_path))
    assert provider is not None
    _emit_trace(
        provider,
        root_name="step",
        context_id="context-a",
        run_id="run-a",
        child_names=("llm.complete", "sandbox.syscall"),
    )
    provider.shutdown()

    store = SpanFileReader(span_path)
    summaries = await store.list_recent_traces()
    assert len(summaries) == 1
    assert summaries[0].root_name == "step"
    assert summaries[0].context_id == "context-a"
    assert summaries[0].inference_id == "run-a"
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


@pytest.mark.asyncio
async def test_native_inference_address_is_written_and_old_span_address_is_read(
    tmp_path: Path,
) -> None:
    span_path = tmp_path / "spans.jsonl"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(span_path))
    assert provider is not None
    tracer = provider.get_tracer("native-inference-address")
    with tracer.start_as_current_span(
        "inference",
        attributes={
            "perdura.context_id": "context-a",
            "perdura.inference_id": "inference-a",
        },
    ):
        pass
    provider.shutdown()
    canonical = json.loads(span_path.read_text())
    assert canonical["inference_id"] == "inference-a"
    assert "run_id" not in canonical
    reader = SpanFileReader(span_path)
    (summary,) = await reader.list_recent_traces(
        context_id=ContextId("context-a"), inference_id=InferenceAddress("inference-a")
    )
    assert summary.inference_id == InferenceAddress("inference-a")

    # A retained span stored under the original field name resolves the same
    # recorded address, without changing its original file.
    historical = {**canonical, "run_id": canonical["inference_id"]}
    del historical["inference_id"]
    historical_path = tmp_path / "historical-spans.jsonl"
    historical_text = json.dumps(historical) + "\n"
    historical_path.write_text(historical_text)
    (restored,) = await SpanFileReader(historical_path).list_recent_traces(
        context_id=ContextId("context-a"), inference_id=InferenceAddress("inference-a")
    )
    assert restored == summary
    assert historical_path.read_text() == historical_text


@pytest.mark.asyncio
async def test_failed_root_span_is_persisted_with_error_status(tmp_path: Path) -> None:
    span_path = tmp_path / "spans.jsonl"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(span_path))
    assert provider is not None
    _emit_trace(
        provider,
        root_name="step",
        context_id="context-a",
        run_id="run-a",
        failed=True,
    )
    provider.shutdown()

    store = SpanFileReader(span_path)
    summaries = await store.list_recent_traces()
    assert summaries[0].status == StatusCode.ERROR.name
    spans = await store.get_trace_spans(summaries[0].trace_id)
    assert spans[0].status_message == "step failed"


@pytest.mark.asyncio
async def test_recent_traces_filter_by_context(tmp_path: Path) -> None:
    span_path = tmp_path / "spans.jsonl"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(span_path))
    assert provider is not None
    _emit_trace(provider, root_name="step", context_id="context-a", run_id="run-a")
    _emit_trace(provider, root_name="step", context_id="context-b", run_id="run-b")
    provider.shutdown()

    store = SpanFileReader(span_path)
    assert len(await store.list_recent_traces()) == 2
    only_a = await store.list_recent_traces(context_id=ContextId("context-a"))
    assert [summary.context_id for summary in only_a] == ["context-a"]


@pytest.mark.asyncio
async def test_retention_keeps_the_beginning_of_a_trace_across_batches(
    tmp_path: Path,
) -> None:
    path = tmp_path / "spans.jsonl"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(path, max_traces=1))
    assert provider is not None
    tracer = provider.get_tracer("capture-test")
    with tracer.start_as_current_span("older"):
        pass
    provider.force_flush()
    with tracer.start_as_current_span("job"):
        for name in ("first", "second", "third"):
            with tracer.start_as_current_span(name):
                pass
            provider.force_flush()
    provider.shutdown()
    reader = SpanFileReader(path)
    (job,) = await reader.list_recent_traces()
    assert [span.name for span in await reader.get_trace_spans(job.trace_id)] == [
        "job",
        "first",
        "second",
        "third",
    ]


@pytest.mark.asyncio
async def test_span_file_keeps_the_newest_traces_within_its_bound(
    tmp_path: Path,
) -> None:
    span_path = tmp_path / "spans.jsonl"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(span_path, max_traces=2))
    assert provider is not None
    for index in range(12):
        _emit_trace(
            provider,
            root_name=f"step-{index}",
            context_id="context-a",
            run_id="run-a",
        )
        provider.force_flush()
    provider.shutdown()

    store = SpanFileReader(span_path)
    summaries = await store.list_recent_traces()
    names = [summary.root_name for summary in summaries]
    assert names == ["step-11", "step-10"]
    assert store.rotated


@pytest.mark.asyncio
async def test_retention_hides_old_traces_before_compacting_the_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "spans.jsonl"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(path, max_traces=10))
    assert provider is not None
    tracer = provider.get_tracer("capture-test")
    for index in range(10):
        with tracer.start_as_current_span(f"step-{index}"):
            pass
    provider.force_flush()
    first = path.read_bytes()
    oldest = (await SpanFileReader(path).list_recent_traces())[-1]
    with tracer.start_as_current_span("step-10"):
        pass
    provider.shutdown()

    reader = SpanFileReader(path)
    assert reader.rotated
    assert await reader.get_trace_spans(oldest.trace_id) == []
    assert [span.root_name for span in await reader.list_recent_traces()] == [
        f"step-{index}" for index in range(10, 0, -1)
    ]
    assert path.exists() and path.read_bytes().startswith(first)

    restarted = build_tracer_provider(CAPTURE_OFF, _capture(path, max_traces=10))
    assert restarted is not None
    with restarted.get_tracer("capture-test").start_as_current_span("step-11"):
        pass
    restarted.shutdown()
    assert [span.root_name for span in await reader.list_recent_traces()] == [
        f"step-{index}" for index in range(11, 1, -1)
    ]
    assert len(reader.read_all()) == 10


@pytest.mark.asyncio
async def test_unknown_trace_id_reads_as_empty(tmp_path: Path) -> None:
    store = SpanFileReader(tmp_path / "spans.jsonl")
    assert await store.get_trace_spans("0" * 32) == []
    assert await store.list_recent_traces() == []


@pytest.mark.asyncio
async def test_a_span_file_that_cannot_be_read_is_not_an_empty_one(
    tmp_path: Path,
) -> None:
    span_path = tmp_path / "spans.jsonl"
    assert SpanFileReader(span_path).read_all() == ()
    # A link to itself cannot be read, by a superuser either.
    span_path.symlink_to(span_path)
    with pytest.raises(OSError, match=span_path.name):
        await SpanFileReader(span_path).list_recent_traces()


async def test_disabled_capture_creates_no_span_file(tmp_path: Path) -> None:
    async with open_trace_capture(
        otel=CAPTURE_OFF,
        tracing=TracingCaptureRuntimeConfig(
            retention_max_traces=500,
            trace_enabled=False,
            retention_max_diagnostics=500,
            evaluation_preset=False,
        ),
        instance_dir=tmp_path,
    ) as store:
        assert store is None
    assert not resolve_span_file_path(tmp_path).exists()
    assert not (tmp_path / "traces.db").exists()


@pytest.mark.asyncio
async def test_enabled_capture_yields_a_span_reader_that_sees_exported_spans(
    tmp_path: Path,
) -> None:
    async with open_trace_capture(
        otel=CAPTURE_OFF,
        tracing=TracingCaptureRuntimeConfig(
            retention_max_traces=500,
            trace_enabled=True,
            retention_max_diagnostics=500,
            evaluation_preset=False,
        ),
        instance_dir=tmp_path,
    ) as store:
        assert store is not None
        assert await store.list_recent_traces() == []
    assert not (tmp_path / "traces.db").exists()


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
            retention_max_traces=500,
            trace_enabled=True,
            evaluation_preset=True,
            retention_max_diagnostics=500,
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
            retention_max_traces=500,
            trace_enabled=True,
            evaluation_preset=False,
            retention_max_diagnostics=500,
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
            retention_max_traces=500,
            trace_enabled=True,
            evaluation_preset=True,
            retention_max_diagnostics=500,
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
            retention_max_traces=500,
            trace_enabled=False,
            retention_max_diagnostics=500,
            evaluation_preset=False,
        ),
        instance_dir=tmp_path,
        capture_binding=binding,
    ):
        # Matches this function's own early return for disabled capture:
        # nothing downstream should read capture_completion_content=True
        # while local capture itself is off.
        assert binding.capture_completion_content is False


@pytest.mark.asyncio
async def test_written_span_file_is_admitted_by_the_storage_gate(
    tmp_path: Path,
) -> None:
    # The instance storage generation gate inspects the whole instance root: a
    # span file placed where it is refused would fail instance startup.
    instance_root = tmp_path / "instance"
    (instance_root / "_instance").mkdir(parents=True)
    span_path = resolve_span_file_path(instance_root)
    provider = build_tracer_provider(CAPTURE_OFF, _capture(span_path))
    assert provider is not None
    _emit_trace(provider, root_name="step", context_id="context-a", run_id="run-a")
    provider.shutdown()
    assert span_path.is_file()

    inspection = await inspect_instance_store_generation(instance_root)
    assert inspection.diagnostics == ()


@pytest.mark.asyncio
async def test_an_existing_trace_database_is_still_admitted_and_left_alone(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    resolve_span_file_path(instance_root).parent.mkdir(parents=True)
    legacy = instance_root / "traces.db"
    with closing(sqlite3.connect(legacy)) as connection:
        connection.execute("CREATE TABLE spans (span_id TEXT)")
        connection.commit()
    before = legacy.read_bytes()

    notices: list[str] = []
    sink = logger.add(notices.append, level="WARNING")
    try:
        for _ in range(2):
            async with open_trace_capture(
                otel=CAPTURE_OFF,
                tracing=TracingCaptureRuntimeConfig(
                    retention_max_traces=500,
                    trace_enabled=True,
                    retention_max_diagnostics=500,
                    evaluation_preset=False,
                ),
                instance_dir=instance_root,
            ) as reader:
                assert reader is not None
                assert await reader.list_recent_traces() == []
    finally:
        logger.remove(sink)
    assert sum(str(legacy) in notice for notice in notices) == 1

    inspection = await inspect_instance_store_generation(instance_root)
    assert inspection.diagnostics == ()
    assert legacy.read_bytes() == before


@pytest.mark.asyncio
async def test_list_limit_must_be_positive(tmp_path: Path) -> None:
    store = SpanFileReader(tmp_path / "spans.jsonl")
    with pytest.raises(ValueError, match="limit must be >= 1"):
        await store.list_recent_traces(0)


@pytest.mark.asyncio
async def test_context_spans_follow_effective_context_across_trace_roots(
    tmp_path: Path,
) -> None:
    """A selected span is readable when its trace root belongs elsewhere.

    Spans that record no Context take their trace root's, so the outside
    root's inherited child stays outside. A selected span with no Run is still
    returned. Listing traces by Context continues to follow the root.
    """

    span_path = tmp_path / "spans.jsonl"
    provider = build_tracer_provider(CAPTURE_OFF, _capture(span_path))
    assert provider is not None
    tracer = provider.get_tracer("context-span-ownership")
    with tracer.start_as_current_span(
        "outside-root",
        attributes={"perdura.context_id": "outside", "perdura.run_id": "outside-run"},
    ):
        with tracer.start_as_current_span("outside-inherited"):
            pass
        with tracer.start_as_current_span(
            "selected-child",
            attributes={
                "perdura.context_id": "selected",
                "perdura.run_id": "selected-run",
            },
        ):
            pass
    with tracer.start_as_current_span(
        "selected-root",
        attributes={"perdura.context_id": "selected", "perdura.run_id": "selected-run"},
    ):
        with tracer.start_as_current_span("inherited-child"):
            pass
    with tracer.start_as_current_span(
        "no-run-root", attributes={"perdura.context_id": "selected"}
    ):
        pass
    provider.shutdown()

    reader = SpanFileReader(span_path)
    owned = await reader.list_context_spans(
        context_ids=(ContextId("selected"),), limit=10
    )
    assert {span.name for span in owned} == {
        "selected-child",
        "selected-root",
        "inherited-child",
        "no-run-root",
    }
    by_name = {span.name: span for span in owned}
    assert by_name["inherited-child"].context_id == ContextId("selected")
    assert by_name["inherited-child"].inference_id == InferenceAddress("selected-run")
    assert by_name["no-run-root"].inference_id is None
    outside = await reader.list_context_spans(
        context_ids=(ContextId("outside"),), limit=10
    )
    assert {span.name for span in outside} == {"outside-root", "outside-inherited"}
    newest = await reader.list_context_spans(
        context_ids=(ContextId("selected"),), limit=1
    )
    assert {span.name for span in newest} == {"no-run-root"}
    rooted = await reader.list_recent_traces(limit=10, context_id=ContextId("selected"))
    assert {summary.root_name for summary in rooted} == {"selected-root", "no-run-root"}
    run_spans = await reader.list_inference_spans(
        context_id=ContextId("selected"), inference_id=InferenceAddress("selected-run")
    )
    assert {span.name for span in run_spans} >= {"selected-root", "inherited-child"}
