"""Recovered behavior: bounded stress reporting and in-process trace capture.

Stress coverage stays test infrastructure driving the ordinary public planes.
Trace coverage reads exported spans through the public trace queries instead of
tracer or database topology.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import anyio
import pytest
from fastapi import FastAPI
from helpers.context_definitions import context_message_registry
from helpers.context_execution import responsible_descriptor
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
    wait_for_personal_context,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.http_sdk_lane_app import LaneHost, application_services, headers
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import Tracer
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.runtime_diagnostics import TracingCaptureRuntimeConfig
from perdura.abi.tool.availability import AgentRole
from perdura.api.http.router_catalog import PLANE_ROUTERS
from perdura.infra.diagnostics.diagnostic_bundle_observability import (
    collect_diagnostic_bundle_observability,
)
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_store_root,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.context_external_creation import LocalExternalContextCreation
from perdura.infra.telemetry.capture import (
    open_trace_capture,
    resolve_trace_database_path,
)
from perdura.infra.telemetry.otel import (
    LocalTraceCapture,
    build_tracer_provider,
    get_tracer,
)
from perdura.infra.telemetry.sqlite_span_exporter import SQLiteSpanExporter
from perdura.infra.telemetry.trace_store import KernelTraceStore
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.current_state import plan_initial_context_state
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.profile_config import OTelConfig, OTelExporterType
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, OperationId
from perdura.sdk import (
    ChannelId as SdkChannelId,
)
from perdura.sdk import Client as SdkClient
from perdura.sdk import (
    ContextId as SdkContextId,
)
from perdura.sdk import (
    MessageLogCursor,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter
from returns.result import Success
from stress.runner import StressConfig, StressObservation, StressReport, run_stress

ROOT_SPAN_NAME = "perdura.run"
CHILD_SPAN_NAMES = ("vfs.dispatch", "llm.generate_streaming")
EXTERNAL_EXPORT_OFF = OTelConfig(exporter_type=OTelExporterType.NONE)


class _MessageLogHealth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    exists: bool
    readable: bool


class _TelemetryProbe(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    database: _MessageLogHealth
    warnings: frozenset[str]


class _PublicHttpRouteConsumer:
    """An ordinary Public HTTP consumer: it only reads the mounted app routes."""

    def __init__(self, application: FastAPI) -> None:
        self._application = application
        self.observed_paths: list[str] = []

    async def execute(self, iteration: int) -> StressObservation:
        schema = self._application.openapi()
        paths = tuple(sorted(schema["paths"]))
        self.observed_paths.extend(paths)
        return StressObservation(
            context_id=f"context-{iteration}",
            run_id=f"run-{iteration}",
            duration_seconds=0.0,
            resource_metrics={"public_routes": float(len(paths))},
        )


def mounted_http_plane_paths() -> tuple[str, ...]:
    """Every path exposed on every mounted HTTP plane of the Application."""

    return tuple(
        sorted(
            str(route.path)
            for routers in PLANE_ROUTERS.values()
            for router in routers
            for route in router.routes
            if hasattr(route, "path")
        )
    )


def emit_one_run_trace(
    traces_db: Path,
    *,
    context_id: str,
    run_id: str,
    retention_max_traces: int = 500,
    additional_exporter: InMemorySpanExporter | None = None,
) -> None:
    """Emit one root span with two children through the real capture exporter."""

    exporter = SQLiteSpanExporter(traces_db, retention_max_traces=retention_max_traces)
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    if additional_exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(additional_exporter))
    emit_run_span_tree(provider.get_tracer("recovered-operations"), context_id, run_id)
    provider.force_flush()
    exporter.shutdown()


def emit_run_span_tree(tracer: Tracer, context_id: str, run_id: str) -> None:
    """Raise one identified root operation with its nested child operations."""

    with tracer.start_as_current_span(
        ROOT_SPAN_NAME,
        attributes={"perdura.context_id": context_id, "perdura.run_id": run_id},
    ):
        for child_name in CHILD_SPAN_NAMES:
            with tracer.start_as_current_span(child_name):
                pass


def capture_config_from_payload(
    payload: dict[str, object],
) -> TracingCaptureRuntimeConfig:
    state = InstanceSettingsState.model_validate(payload)
    return TracingCaptureRuntimeConfig(
        trace_enabled=state.trace_enabled,
        retention_max_traces=state.retention_max_traces,
        evaluation_preset=state.evaluation_preset,
    )


async def seed_context_root(store_root: Path, context_id: ContextId) -> Path:
    """Seed one durable Context root whose message log is probed for health."""

    context_root = context_store_root(store_root, context_id)
    state = ContextState(
        record=ContextRecord(
            context_id=str(context_id),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Diagnostic probe",
            goal="Probe Context storage health",
        ),
    )
    message_log = await SQLiteMessageLog.create_exclusive(
        context_store_path(store_root, context_id),
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(context_id)),
        initial_plan=plan_initial_context_state(state),
    )
    await message_log.close()
    return context_root


def telemetry_probe(store_root: Path, context_id: str, run_id: str) -> _TelemetryProbe:
    result = collect_diagnostic_bundle_observability(
        store_root=store_root,
        context_id=context_id,
        run_id=run_id,
        generated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    payloads = {payload.relative_path: payload.content for payload in result.files}
    report = TypeAdapter(dict[str, object]).validate_json(
        payloads["observability/db-health.json"]
    )
    warnings = {warning.code for warning in result.warnings}
    return _TelemetryProbe(
        database=_MessageLogHealth.model_validate(report.get("message_log")),
        warnings=frozenset(warnings),
    )


async def _provision_context(
    host: LaneHost, label: str, *, parent_id: ContextId
) -> str:
    services = application_services(host)
    context_id = ContextId(f"stress-{label}")
    intent = ContextProvisioningIntent(
        context_id=context_id,
        parent_context_id=parent_id,
        layer=AgentRole.PERSONAL if parent_id is None else AgentRole.WORKSPACE,
        operation_id=OperationId(f"stress:{label}"),
        title=f"Stress {label}",
        goal="Exercise Context channel delivery and resumable events",
        initial_declarations=ContextDeclarations(),
        initial_responsible=responsible_descriptor(context_id),
        parent_endpoint=responsible_descriptor(parent_id),
    )
    creation = services.context_creation
    assert isinstance(creation, LocalExternalContextCreation)
    entry = await host.loop.run(lambda: creation.provisioning.create(intent))
    if entry.intent != intent:
        raise RuntimeError("Context provisioning returned a different intent")
    return str(context_id)


@pytest.mark.anyio
async def test_bounded_public_stress_run_writes_a_machine_readable_ci_report(
    tmp_path: Path,
) -> None:
    application = create_test_http_app(tmp_path / "instance")
    consumer = _PublicHttpRouteConsumer(application)

    report = await run_stress(
        consumer,
        StressConfig(mode="http", scenario="public-route-read", iterations=3),
    )
    output = report.write(tmp_path / "artifacts" / "stress-report.json")

    assert output.is_file()
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["mode"] == "http"
    assert payload["scenario"] == "public-route-read"
    assert payload["operation_count"] == 3
    assert payload["slo_failures"] == []
    assert payload["resource_metrics"]["public_routes"] > 0
    assert payload["context_ids"] == ["context-0", "context-1", "context-2"]
    assert payload["run_ids"] == ["run-0", "run-1", "run-2"]


@pytest.mark.anyio
async def test_stress_report_is_produced_without_any_runtime_object_or_store(
    tmp_path: Path,
) -> None:
    class _RemoteSdkShapedConsumer:
        async def execute(self, iteration: int) -> StressObservation:
            if iteration == 2:
                raise TimeoutError("remote call exceeded its budget")
            return StressObservation(run_id=f"run-{iteration}")

    report = await run_stress(
        _RemoteSdkShapedConsumer(),
        StressConfig(mode="sdk", scenario="run-status", iterations=4),
    )
    output = report.write(tmp_path / "stress-report.json")

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["operation_count"] == 3
    assert payload["slo_failures"] == ["iteration_2:TimeoutError"]
    assert payload["context_ids"] == []


def test_no_public_plane_exposes_a_stress_capability() -> None:
    paths = mounted_http_plane_paths()

    assert len(paths) > 20
    assert not [path for path in paths if "stress" in path.lower()]
    assert not [
        name
        for name in dir(SdkClient)
        if "stress" in name.lower() and not name.startswith("_")
    ]


@pytest.mark.anyio
async def test_enabled_capture_records_one_root_with_correctly_parented_children(
    tmp_path: Path,
) -> None:
    traces_db = tmp_path / "traces.db"
    emit_one_run_trace(traces_db, context_id="context-topology", run_id="run-topology")

    store = KernelTraceStore(traces_db)
    summaries = await store.list_recent_traces(50)
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.root_name == ROOT_SPAN_NAME
    assert summary.context_id == "context-topology"
    assert summary.run_id == "run-topology"
    assert summary.span_count == 3

    spans = await store.get_trace_spans(summary.trace_id)
    await store.close()

    assert {span.trace_id for span in spans} == {summary.trace_id}
    roots = [span for span in spans if span.parent_span_id is None]
    assert len(roots) == 1
    assert roots[0].name == ROOT_SPAN_NAME
    known_span_ids = {span.span_id for span in spans}
    children = [span for span in spans if span.parent_span_id is not None]
    assert {span.name for span in children} == set(CHILD_SPAN_NAMES)
    assert all(span.parent_span_id == roots[0].span_id for span in children)
    assert known_span_ids >= {span.span_id for span in children}


@pytest.mark.anyio
async def test_local_capture_is_independent_of_external_exporter_presence(
    tmp_path: Path,
) -> None:
    alone_db = tmp_path / "alone.db"
    emit_one_run_trace(alone_db, context_id="context-alone", run_id="run-alone")

    external = InMemorySpanExporter()
    coexisting_db = tmp_path / "coexisting.db"
    emit_one_run_trace(
        coexisting_db,
        context_id="context-coexisting",
        run_id="run-coexisting",
        additional_exporter=external,
    )

    alone_store = KernelTraceStore(alone_db)
    coexisting_store = KernelTraceStore(coexisting_db)
    alone = await alone_store.list_recent_traces(50)
    coexisting = await coexisting_store.list_recent_traces(50)
    await alone_store.close()
    await coexisting_store.close()

    assert len(alone) == 1
    assert len(coexisting) == 1
    assert alone[0].span_count == coexisting[0].span_count == 3
    assert {span.name for span in external.get_finished_spans()} == {
        ROOT_SPAN_NAME,
        *CHILD_SPAN_NAMES,
    }


@pytest.mark.anyio
async def test_disabled_capture_records_no_local_traces(tmp_path: Path) -> None:
    """Disabled capture records nothing; the enabled arm proves the switch is live.

    Both arms go through ``open_trace_capture``, the boundary that owns the
    capture decision. The enabled arm raises its spans through a provider built
    by the same production ``build_tracer_provider`` from the same resolved
    database location instead of the process-global tracer: that singleton is
    installed once per process, so reading it here would make the outcome
    depend on whether another test opened an Instance first.
    """

    disabled_dir = tmp_path / "disabled-instance"
    disabled_dir.mkdir()
    async with open_trace_capture(
        otel=EXTERNAL_EXPORT_OFF,
        tracing=TracingCaptureRuntimeConfig(
            trace_enabled=False, retention_max_traces=500, evaluation_preset=False
        ),
        instance_dir=disabled_dir,
    ) as disabled_store:
        assert disabled_store is None
        emit_run_span_tree(get_tracer(), "context-disabled", "run-disabled")

    assert not resolve_trace_database_path(disabled_dir).exists()
    assert list(disabled_dir.iterdir()) == []

    enabled_dir = tmp_path / "enabled-instance"
    enabled_dir.mkdir()
    enabled_tracing = TracingCaptureRuntimeConfig(
        trace_enabled=True, retention_max_traces=500, evaluation_preset=False
    )
    async with open_trace_capture(
        otel=EXTERNAL_EXPORT_OFF,
        tracing=enabled_tracing,
        instance_dir=enabled_dir,
    ) as enabled_store:
        assert enabled_store is not None
        enabled_db = resolve_trace_database_path(enabled_dir)
        assert enabled_db.is_file()

        provider = build_tracer_provider(
            EXTERNAL_EXPORT_OFF,
            LocalTraceCapture(
                db_path=enabled_db,
                retention_max_traces=enabled_tracing.retention_max_traces,
            ),
        )
        assert provider is not None
        emit_run_span_tree(
            provider.get_tracer("recovered-operations"),
            "context-enabled",
            "run-enabled",
        )
        provider.shutdown()

        summaries = await enabled_store.list_recent_traces(50)

    assert [summary.context_id for summary in summaries] == ["context-enabled"]
    assert summaries[0].span_count == 1 + len(CHILD_SPAN_NAMES)


def test_explicit_observability_setting_controls_the_resolved_capture_outcome() -> None:
    resolved = capture_config_from_payload(
        {"trace_enabled": "false", "retention_max_traces": "123"}
    )

    assert resolved.trace_enabled is False
    assert resolved.retention_max_traces == 123


def test_absent_observability_setting_uses_the_approved_enabled_default() -> None:
    resolved = capture_config_from_payload({})

    assert resolved.trace_enabled is True
    assert resolved.retention_max_traces == 500


@pytest.mark.anyio
async def test_retention_prunes_whole_traces_instead_of_orphaning_spans(
    tmp_path: Path,
) -> None:
    traces_db = tmp_path / "traces.db"
    for index in range(4):
        emit_one_run_trace(
            traces_db,
            context_id=f"context-{index}",
            run_id=f"run-{index}",
            retention_max_traces=2,
        )

    store = KernelTraceStore(traces_db)
    summaries = await store.list_recent_traces(50)
    assert len(summaries) == 2
    for summary in summaries:
        spans = await store.get_trace_spans(summary.trace_id)
        assert summary.span_count == 3
        assert len(spans) == 3
        assert len([span for span in spans if span.parent_span_id is None]) == 1
    await store.close()


@pytest.mark.anyio
async def test_public_debug_metrics_stay_readable_while_trace_retention_runs(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    context_id = "context-metrics"
    run_id = "run-metrics"
    await seed_context_root(store_root, context_id)
    traces_db = tmp_path / "traces.db"
    for index in range(4):
        emit_one_run_trace(
            traces_db,
            context_id=f"context-{index}",
            run_id=f"run-{index}",
            retention_max_traces=2,
        )

    probe = telemetry_probe(store_root, context_id, run_id)

    assert probe.database.exists is True
    assert probe.database.readable is True
    assert {"message_log_missing", "message_log_unreadable"}.isdisjoint(probe.warnings)


@pytest.mark.anyio
async def test_context_scoped_telemetry_stops_being_observable_once_the_job_is_deleted(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    context_id = "context-purge"
    run_id = "run-purge"
    context_root = await seed_context_root(store_root, ContextId(context_id))

    before = telemetry_probe(store_root, context_id, run_id)
    assert before.database.exists is True
    assert before.database.readable is True

    shutil.rmtree(context_root)

    after = telemetry_probe(store_root, context_id, run_id)
    assert after.database.exists is False
    assert "message_log_missing" in after.warnings


@pytest.mark.anyio
async def test_trace_listing_is_newest_first_and_respects_the_validated_limit(
    tmp_path: Path,
) -> None:
    traces_db = tmp_path / "traces.db"
    for index in range(3):
        emit_one_run_trace(
            traces_db, context_id=f"context-{index}", run_id=f"run-{index}"
        )

    store = KernelTraceStore(traces_db)
    everything = await store.list_recent_traces(50)
    bounded = await store.list_recent_traces(2)
    await store.close()

    assert [summary.context_id for summary in everything] == [
        "context-2",
        "context-1",
        "context-0",
    ]
    assert [summary.start_ns for summary in everything] == sorted(
        (summary.start_ns for summary in everything), reverse=True
    )
    assert [summary.context_id for summary in bounded] == ["context-2", "context-1"]


@pytest.mark.anyio
async def test_trace_detail_returns_start_ordered_spans_for_a_known_trace(
    tmp_path: Path,
) -> None:
    traces_db = tmp_path / "traces.db"
    emit_one_run_trace(traces_db, context_id="context-detail", run_id="run-detail")

    store = KernelTraceStore(traces_db)
    trace_id = (await store.list_recent_traces(50))[0].trace_id
    spans = await store.get_trace_spans(trace_id)
    await store.close()

    assert len(spans) == 3
    starts = [span.start_ns for span in spans]
    assert starts == sorted(starts)
    assert spans[0].name == ROOT_SPAN_NAME


@pytest.mark.anyio
async def test_empty_store_and_unknown_trace_identity_return_empty_public_results(
    tmp_path: Path,
) -> None:
    empty_store = KernelTraceStore(tmp_path / "empty.db")
    assert await empty_store.list_recent_traces(50) == []
    assert await empty_store.get_trace_spans("deadbeef") == []
    await empty_store.close()

    populated_db = tmp_path / "populated.db"
    emit_one_run_trace(populated_db, context_id="context-known", run_id="run-known")
    populated_store = KernelTraceStore(populated_db)
    assert await populated_store.get_trace_spans("deadbeef") == []
    assert len(await populated_store.list_recent_traces(50)) == 1
    await populated_store.close()


@dataclass
class _PublicChannelStressConsumer:
    host: LaneHost
    context_id: str
    label: str
    cursor: MessageLogCursor | None = None
    posted: list[str] = field(default_factory=list)
    observed: list[str] = field(default_factory=list)

    async def execute(self, iteration: int) -> StressObservation:
        started = time.monotonic()
        context_id = ContextId(self.context_id)
        channel_id = operator_channel_id(context_id)
        opened = await self.host.sdk.channels.open_stream(
            SdkContextId(self.context_id),
            SdkChannelId(str(channel_id)),
            after_cursor=self.cursor,
        )
        if not isinstance(opened, Success):
            raise ValueError(f"stress stream refused: {opened}")
        stream = opened.unwrap()
        if not isinstance(stream, AsyncGenerator):
            raise TypeError("SDK stream must support deterministic close")
        async with aclosing(stream):
            key = f"{self.label}-{iteration}"
            path = f"/api/v1/contexts/{self.context_id}/channels/{channel_id}/messages"
            payload = {"message": key}
            response = await self.host.http.post(
                path, json=payload, headers=headers(key, key)
            )
            response.raise_for_status()
            message_id = str(response.json()["message_id"])
            self.posted.append(message_id)
            repeated = await self.host.http.post(
                path, json=payload, headers=headers(f"{key}-retry", key)
            )
            repeated.raise_for_status()
            if str(repeated.json()["message_id"]) != message_id:
                raise ValueError("idempotent delivery changed its message identity")
            async for event in stream:
                if event.kind.value != "message" or event.data is None:
                    continue
                self.observed.append(str(event.data.message_id))
                if self.observed[-1] != message_id or event.cursor is None:
                    raise ValueError(
                        "SSE order or resume cursor did not match delivery"
                    )
                self.cursor = MessageLogCursor(event.cursor)
                break
            else:
                raise ValueError("SSE ended without the accepted message")
        return StressObservation(
            context_id=self.context_id,
            duration_seconds=time.monotonic() - started,
            resource_metrics={
                "writes": 1.0,
                "idempotent_retries": 1.0,
                "events": 1.0,
                "elapsed_seconds": time.monotonic() - started,
            },
        )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("channels", "rounds", "scenario"),
    [
        pytest.param(2, 8, "public-http-ci", id="ci"),
        pytest.param(
            4, 32, "public-http-manual", id="manual", marks=pytest.mark.stress_replay
        ),
    ],
)
async def test_concurrent_public_delivery_and_resumable_sse_produce_stress_reports(
    host: LaneHost, tmp_path: Path, channels: int, rounds: int, scenario: str
) -> None:
    async def consumer(
        index: int, parent_id: ContextId
    ) -> _PublicChannelStressConsumer:
        label = f"{scenario}-{index}"
        context_id = await _provision_context(host, label, parent_id=parent_id)
        return _PublicChannelStressConsumer(host, context_id, label)

    async def settle_conversation(driver: _PublicChannelStressConsumer) -> None:
        expected = frozenset(driver.posted)

        def settled(snapshot: ContextState) -> bool:
            inputs = {
                str(item.message_id): item for item in snapshot.conversation_inputs
            }
            return (
                expected <= inputs.keys()
                and all(
                    inputs[message_id].assigned_run_id is not None
                    for message_id in expected
                )
                and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs)
            )

        await host.loop.run(
            lambda: wait_for_context_state(
                host_server_state(host.app),
                context_id=driver.context_id,
                predicate=settled,
                what="all accepted stress messages assigned and Conversation Runs settled",
            )
        )

    report_root = Path(os.environ.get("STRESS_REPORT_DIR", str(tmp_path)))
    consumers: list[_PublicChannelStressConsumer] = []

    async def exercise(
        index: int, driver: _PublicChannelStressConsumer
    ) -> StressReport:
        report = await run_stress(
            driver,
            StressConfig(
                mode="http",
                scenario=scenario,
                iterations=rounds,
                budget_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            ),
        )
        report.write(report_root / f"{scenario}-{index}.json")
        return report

    async def failure_observations() -> list[dict[str, object]]:
        runtime = host_server_state(host.app).services.runtime
        observations: list[dict[str, object]] = []
        for driver in consumers:
            snapshot = runtime.resident_state(driver.context_id)
            observations.append(
                {
                    "progress": describe_context_progress(snapshot),
                    "inputs": [
                        {
                            "message_id": str(item.message_id),
                            "assigned_run_id": None
                            if item.assigned_run_id is None
                            else str(item.assigned_run_id),
                        }
                        for item in snapshot.conversation_inputs
                    ],
                }
            )
        return observations

    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            parent_id = await host.loop.run(
                lambda: wait_for_personal_context(application_services(host))
            )
            consumers = await asyncio.gather(
                *(consumer(index, parent_id) for index in range(channels))
            )
            reports = await asyncio.gather(
                *(exercise(index, driver) for index, driver in enumerate(consumers))
            )
            await asyncio.gather(*(settle_conversation(driver) for driver in consumers))
    except BaseException as failure:
        with anyio.CancelScope(shield=True):
            observations: list[dict[str, object]] = []
            observation_error: str | None = None
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    observations = await host.loop.run(failure_observations)
            except Exception as capture_error:
                observation_error = type(capture_error).__name__
            try:
                report_root.mkdir(parents=True, exist_ok=True)
                (report_root / f"{scenario}-settlement-failure.json").write_text(
                    json.dumps(
                        {
                            "diagnostic_only": True,
                            "overall_outcome": "failed",
                            "failure_type": type(failure).__name__,
                            "contexts": observations,
                            "observation_error": observation_error,
                        },
                        sort_keys=True,
                    )
                )
            except OSError as capture_error:
                logger.warning(
                    "Stress failure evidence unavailable: {}",
                    type(capture_error).__name__,
                )
        raise
    for driver, report in zip(consumers, reports, strict=True):
        assert report.slo_failures == ()
        assert report.operation_count == rounds
        assert driver.observed == driver.posted
        assert len(set(driver.observed)) == rounds
        assert {
            key: report.resource_metrics[key]
            for key in ("writes", "idempotent_retries", "events")
        } == {
            "writes": float(rounds),
            "idempotent_retries": float(rounds),
            "events": float(rounds),
        }
        assert report.resource_metrics["elapsed_seconds"] > 0
        assert set(report.context_ids) == {driver.context_id}
        assert report.run_ids == ()


pytestmark = pytest.mark.contract_family("runtime.host")
