"""Compose recorded operator diagnostics without opening an execution Host."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.cli.composition.state_snapshot import read_committed_instance_state
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.diagnostics.recorded_reads import RecordedObservabilityReads
from perdura.infra.diagnostics.store_usage import StoreUsageReader
from perdura.infra.runtime.execution.task_environment_cache import (
    shared_task_environment_cache,
)
from perdura.infra.runtime.instance_lock import InstanceLock, instance_lock_path
from perdura.infra.telemetry.runtime_diagnostics import (
    SQLiteRuntimeDiagnosticStore,
    resolve_runtime_diagnostic_database_path,
)
from perdura.infra.telemetry.span_file import SpanFileReader, resolve_span_file_path


@dataclass(frozen=True)
class RecordedDiagnosticServices:
    diagnostics: DiagnosticsQueries


@asynccontextmanager
async def open_recorded_diagnostics(
    store_root: Path,
) -> AsyncIterator[RecordedDiagnosticServices]:
    instance = await read_committed_instance_state(store_root)
    database = resolve_runtime_diagnostic_database_path(store_root)
    span_path = resolve_span_file_path(store_root)
    holder = InstanceLock.read_live_holder(instance_lock_path(store_root))
    async with AsyncExitStack() as resources:
        span_reader = SpanFileReader(span_path)
        diagnostic_store: SQLiteRuntimeDiagnosticStore | None = None
        if database.is_file():
            diagnostic_store = SQLiteRuntimeDiagnosticStore(
                database, retention_max_records=1, read_only=True
            )
            resources.callback(diagnostic_store.close)
        reads = RecordedObservabilityReads(
            instance_root=store_root,
            instance=instance,
            span_reader=span_reader,
            diagnostic_store=diagnostic_store,
            host_runtime_id=None if holder is None else holder.runtime_id,
            store_usage=StoreUsageReader(
                instance_root=store_root,
                directory=lambda: instance.contexts,
                shared_task_environment_root=shared_task_environment_cache(
                    store_root
                ).root,
            ),
        )
        provider = ObservabilityQueryProvider(reads)
        resources.push_async_callback(provider.aclose)
        yield RecordedDiagnosticServices(DiagnosticsQueries(provider))
