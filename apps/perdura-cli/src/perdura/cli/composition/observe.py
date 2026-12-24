"""Compose recorded operator diagnostics without opening an execution Host."""

import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

import httpx
from anyio import to_thread
from perdura.abi.json import JsonValue
from perdura.abi.observability import UsageView
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.cli.composition.state_snapshot import read_committed_instance_state
from perdura.infra.diagnostics.observability_query import (
    InstanceReports,
    ObservabilityQueryProvider,
)
from perdura.infra.diagnostics.recorded_reads import RecordedObservabilityReads
from perdura.infra.diagnostics.store_usage import StoreUsageReader
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.execution.task_environment_cache import (
    shared_task_environment_cache,
)
from perdura.infra.runtime.instance_lock import InstanceLock, instance_lock_path
from perdura.infra.telemetry.resource_sampler import (
    ResourceSample,
    read_resource_samples,
    resolve_resource_file_path,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    RuntimeDiagnosticFileReader,
    resolve_runtime_diagnostic_file_path,
)
from perdura.infra.telemetry.span_file import SpanFileReader, resolve_span_file_path
from perdura.infra.telemetry.usage_file import (
    BucketKey,
    UsageBucket,
    read_usage_buckets,
    resolve_usage_file_path,
)
from perdura.primitive.identities import ContextId, InferenceAddress


@dataclass(frozen=True)
class RecordedDiagnosticServices:
    diagnostics: DiagnosticsQueries


@asynccontextmanager
async def open_recorded_diagnostics(
    store_root: Path,
) -> AsyncIterator[RecordedDiagnosticServices]:
    instance = await read_committed_instance_state(store_root)
    span_path = resolve_span_file_path(store_root)
    holder = InstanceLock.read_live_holder(instance_lock_path(store_root))
    span_reader = SpanFileReader(span_path)
    reads = RecordedObservabilityReads(
        instance_root=store_root,
        instance=instance,
        span_reader=span_reader,
        diagnostic_store=RuntimeDiagnosticFileReader(
            resolve_runtime_diagnostic_file_path(store_root)
        ),
        host_runtime_id=None if holder is None else holder.runtime_id,
        store_usage=StoreUsageReader(
            instance_root=store_root,
            directory=lambda: instance.contexts,
            shared_task_environment_root=shared_task_environment_cache(store_root).root,
        ),
    )
    provider = ObservabilityQueryProvider(reads)

    async def recorded_usage(context_id: ContextId) -> UsageView:
        return await reads.usage(context_id=context_id, inference_id=None)

    async def recorded_buckets() -> Mapping[BucketKey, UsageBucket]:
        return await to_thread.run_sync(
            read_usage_buckets, resolve_usage_file_path(store_root)
        )

    async def recorded_samples() -> tuple[ResourceSample, ...]:
        return await to_thread.run_sync(
            read_resource_samples, resolve_resource_file_path(store_root)
        )

    yield RecordedDiagnosticServices(
        DiagnosticsQueries(
            provider,
            instance_reports=InstanceReports(
                usage=recorded_usage,
                directory=lambda: instance.contexts,
                buckets=recorded_buckets,
                samples=recorded_samples,
            ),
        )
    )


HOST_READ_SECONDS = 60.0


def read_from_running_host(
    store_root: Path, path: str, params: Mapping[str, str | float]
) -> JsonValue | None:
    """One operator read from the Host holding the Instance; None without one."""
    holder = InstanceLock.read_live_holder(instance_lock_path(store_root))
    if holder is None or holder.listen_origin is None:
        return None
    try:
        token = InstanceApiToken(store_root).read()
        with httpx.Client(
            base_url=holder.listen_origin, timeout=HOST_READ_SECONDS, trust_env=False
        ) as client:
            response = client.get(
                path,
                params=dict(params),
                headers={"Authorization": f"Bearer {token}"},
            )
    except (OSError, ValueError, httpx.HTTPError) as error:
        raise ValueError(
            f"The running Host (pid {holder.pid}) did not answer at "
            f"{holder.listen_origin} ({type(error).__name__})."
        ) from None
    if response.status_code != httpx.codes.OK:
        raise ValueError(
            f"The running Host refused the read (HTTP {response.status_code}): "
            f"{response.text[:500]}"
        )
    return response.json()


def read_recorded_diagnostic_records(
    store_root: Path,
    *,
    context_id: ContextId | None,
    inference_id: InferenceAddress | None,
    code_run_id: str | None,
    since: float | None,
    limit: int,
) -> tuple[RuntimeDiagnosticRecord, ...]:
    """The newest matching records of the diagnostics files, Host or no Host."""
    reader = RuntimeDiagnosticFileReader(
        resolve_runtime_diagnostic_file_path(store_root)
    )
    matching = (
        record
        for record in reader.list_records(
            context_id=context_id, inference_id=inference_id, limit=sys.maxsize
        )
        if (code_run_id is None or record.code_run_id == code_run_id)
        and (since is None or record.occurred_at >= since)
    )
    return tuple(islice(matching, limit))
