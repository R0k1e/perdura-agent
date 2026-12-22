"""End-to-end trace reads through a real application host.

Booting the host creates no trace database, spans land in the Instance span
file at a location the storage generation gate admits, an instance whose
previous run left spans reopens and still reads them, and an instance that
still carries an unused `traces.db` from an earlier release keeps starting.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.config_service import build_test_bootstrap_config
from helpers.http_sdk_lane_app import open_lane_host
from helpers.instance_cache import plugin_package_root_store_for_tests
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.telemetry.span_file import (
    JsonlSpanExporter,
    SpanFileReader,
    resolve_span_file_path,
)
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.primitive.identities import ContextId

CONTEXT_ID = "context-trace-1"
RUN_ID = "run-trace-1"


def _write_trace(span_path: Path, *, root_name: str = "step") -> None:
    """Write one Step trace into an instance's span file.

    Spans go through a private provider, not the process-global tracer: the
    global provider is installed once per process, so in a suite where another
    test opened a host first these spans would land in that host's span file
    and make this test order-dependent. The global install path itself is
    covered by the trace-capture unit tests, which own provider construction.
    """
    exporter = JsonlSpanExporter(span_path)
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    identity = {
        "perdura.context_id": CONTEXT_ID,
        "perdura.run_id": RUN_ID,
        "perdura.step_id": "recorded-step",
    }
    with tracer.start_as_current_span(root_name, attributes=identity):
        with tracer.start_as_current_span("llm.complete", attributes=identity):
            pass
    provider.shutdown()


@pytest.mark.anyio
async def test_host_creates_no_trace_database_and_serves_spans_from_the_span_file(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        assert not (tmp_path / "traces.db").exists()
        _write_trace(resolve_span_file_path(tmp_path))

        store = SpanFileReader(resolve_span_file_path(tmp_path))
        traces = await store.list_recent_traces()
        assert len(traces) == 1
        summary = traces[0]
        assert summary.root_name == "step"
        assert summary.context_id == CONTEXT_ID
        assert summary.inference_id == RUN_ID
        assert summary.span_count == 2

        spans = await store.get_trace_spans(summary.trace_id)
        assert [span.name for span in spans] == ["step", "llm.complete"]
        assert spans[1].parent_span_id == spans[0].span_id

        scoped = await store.list_recent_traces(context_id=ContextId(CONTEXT_ID))
        assert len(scoped) == 1
        other = await store.list_recent_traces(context_id=ContextId("context-absent"))
        assert other == []


@pytest.mark.anyio
async def test_instance_reopens_and_reads_traces_left_by_a_previous_run(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        pass
    _write_trace(resolve_span_file_path(tmp_path))

    # The storage generation gate runs on every open: a span file left by
    # a previous run must not reject the next startup, and its traces must
    # still be readable.
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        store = SpanFileReader(resolve_span_file_path(tmp_path))
        replayed = await store.list_recent_traces()
        assert [summary.root_name for summary in replayed] == ["step"]


@pytest.mark.anyio
async def test_the_dashboard_lists_a_recorded_step_trace_as_a_code_run(
    tmp_path: Path,
) -> None:
    async with open_lane_host(tmp_path) as host:
        _write_trace(resolve_span_file_path(tmp_path))
        listed = await host.http.get(
            f"/ui-api/v1/diagnostics/traces?context_id={CONTEXT_ID}"
        )
        assert listed.status_code == 200, listed.text
        (trace,) = listed.json()
        assert trace["root_name"] == "code_run"
        read = await host.http.get(f"/ui-api/v1/diagnostics/traces/{trace['trace_id']}")
        assert read.status_code == 200, read.text
        root, call = read.json()
        assert (root["name"], call["name"]) == ("code_run", "llm.complete")
        assert root["attributes"]["perdura.code_run_id"] == "recorded-step"


@pytest.mark.anyio
async def test_unknown_trace_id_reads_as_an_empty_span_list(tmp_path: Path) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        store = SpanFileReader(resolve_span_file_path(tmp_path))
        spans = await store.get_trace_spans("0" * 32)
        assert spans == []


@pytest.mark.anyio
async def test_instance_with_an_unused_trace_database_keeps_starting_untouched(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        pass
    legacy = tmp_path / "traces.db"
    with closing(sqlite3.connect(legacy)) as connection:
        connection.execute("CREATE TABLE spans (span_id TEXT)")
        connection.commit()
    before = legacy.read_bytes()

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        pass

    assert legacy.read_bytes() == before


pytestmark = pytest.mark.contract_family("runtime.host")
