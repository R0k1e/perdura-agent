"""End-to-end trace reads through a real application host.

Proves the wiring nobody could see before: booting the host opens the instance
trace database at a location the storage generation gate admits, the dashboard
query boundary serves the traces in it, and an instance whose previous run left
traces reopens and still serves them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.config_service import build_test_bootstrap_config
from helpers.instance_cache import plugin_package_root_store_for_tests
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.telemetry.capture import resolve_trace_database_path
from perdura.infra.telemetry.sqlite_span_exporter import SQLiteSpanExporter
from perdura.infra.telemetry.trace_store import KernelTraceStore
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.primitive.identities import ContextId

CONTEXT_ID = "context-trace-1"
RUN_ID = "run-trace-1"


def _write_trace(db_path: Path, *, root_name: str = "step") -> None:
    """Write one Step trace into an instance's trace database.

    Spans go through a private provider, not the process-global tracer: the
    global provider is installed once per process, so in a suite where another
    test opened a host first these spans would land in that host's database
    and make this test order-dependent. The global install path itself is
    covered by the trace-capture unit tests, which own provider construction.
    """
    exporter = SQLiteSpanExporter(db_path, retention_max_traces=50)
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    identity = {"perdura.context_id": CONTEXT_ID, "perdura.run_id": RUN_ID}
    with tracer.start_as_current_span(root_name, attributes=identity):
        with tracer.start_as_current_span("llm.complete", attributes=identity):
            pass
    provider.shutdown()


@pytest.mark.anyio
async def test_host_serves_captured_traces_through_the_query_boundary(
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
        assert resolve_trace_database_path(tmp_path).is_file()
        _write_trace(resolve_trace_database_path(tmp_path))

        store = KernelTraceStore(resolve_trace_database_path(tmp_path))
        traces = await store.list_recent_traces()
        assert len(traces) == 1
        summary = traces[0]
        assert summary.root_name == "step"
        assert summary.context_id == CONTEXT_ID
        assert summary.run_id == RUN_ID
        assert summary.span_count == 2

        spans = await store.get_trace_spans(summary.trace_id)
        assert [span.name for span in spans] == ["step", "llm.complete"]
        assert spans[1].parent_span_id == spans[0].span_id

        scoped = await store.list_recent_traces(context_id=ContextId(CONTEXT_ID))
        assert len(scoped) == 1
        other = await store.list_recent_traces(context_id=ContextId("context-absent"))
        assert other == []
        await store.close()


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
    _write_trace(resolve_trace_database_path(tmp_path))

    # The storage generation gate runs on every open: a trace database left by
    # a previous run must not reject the next startup, and its traces must
    # still be readable.
    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        store = KernelTraceStore(resolve_trace_database_path(tmp_path))
        replayed = await store.list_recent_traces()
        assert [summary.root_name for summary in replayed] == ["step"]
        await store.close()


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
        store = KernelTraceStore(resolve_trace_database_path(tmp_path))
        spans = await store.get_trace_spans("0" * 32)
        assert spans == []
        await store.close()


pytestmark = pytest.mark.contract_family("runtime.host")
