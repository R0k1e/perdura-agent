"""CLI observations reuse the native operator diagnostic computation."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from helpers.context_execution import responsible_descriptor
from helpers.instance_administration import open_instance_administration
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.long_context_reads import (
    LongContextObservabilityReads,
    call_context,
)
from perdura import __main__ as cli_entrypoint
from perdura.abi.json import JsonObject
from perdura.abi.observability import SpanRecord, UsageSummaryView, UsageView
from perdura.abi.plugin.provider import CostBasis
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import BoundaryProblem, NotFoundBoundaryError
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.cli.commands.observe import (
    context_command,
    observe_app,
    trace_command,
    usage_command,
)
from perdura.cli.context import (
    CliCompositionReference,
    CliDependencies,
    CliProviderDependencies,
)
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)
from perdura.infra.telemetry.capture import resolve_trace_database_path
from perdura.infra.telemetry.runtime_diagnostics import SQLiteRuntimeDiagnosticStore
from perdura.infra.telemetry.trace_store import KernelTraceStore
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import (
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.context_provisioning_definitions import (
    ACKNOWLEDGE_CONTEXT,
    MARK_CONTEXTS_DELETING,
    PROVISION_CONTEXT,
    AcknowledgeContext,
    MarkContextsDeleting,
    ProvisionContext,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from returns.result import Failure
from typer.testing import CliRunner
from unit.host.diagnostics.diagnostic_bundle_fixtures import seed_message_log


async def _commit_recorded_context_directory(
    root: Path,
    phase: ContextProvisioningPhase,
    opening: str = "opened",
):
    context_id = ContextId("recorded-context")
    async with open_instance_administration(root) as runtime:
        parent = (
            ContextId("personal")
            if phase is ContextProvisioningPhase.DELETING
            else None
        )
        if parent is not None:
            await runtime.submit_instance(
                Command(
                    command_id=CommandId("personal-provision"),
                    name=PROVISION_CONTEXT,
                    data=ProvisionContext(
                        intent=ContextProvisioningIntent(
                            context_id=parent,
                            parent_context_id=None,
                            layer=AgentRole.PERSONAL,
                            operation_id=OperationId("personal-provision"),
                            title="Personal",
                            goal="",
                            initial_responsible=responsible_descriptor(parent),
                            initial_declarations=ContextDeclarations(),
                            parent_endpoint=None,
                        ),
                        message_id=MessageId("personal-provision"),
                        occurred_at=OccurredAt(0),
                    ),
                )
            )
            await runtime.submit_instance(
                Command(
                    command_id=CommandId("personal-acknowledge"),
                    name=ACKNOWLEDGE_CONTEXT,
                    data=AcknowledgeContext(
                        context_id=parent,
                        provisioning_message_id=MessageId("personal-provision"),
                        opened_message_id=MessageId("personal-opened"),
                        message_id=MessageId("personal-ready"),
                        occurred_at=OccurredAt(0),
                    ),
                )
            )
        await runtime.submit_instance(
            Command(
                command_id=CommandId("provision"),
                name=PROVISION_CONTEXT,
                data=ProvisionContext(
                    intent=ContextProvisioningIntent(
                        context_id=context_id,
                        parent_context_id=parent,
                        layer=AgentRole.PERSONAL
                        if parent is None
                        else AgentRole.WORKSPACE,
                        operation_id=OperationId("provision"),
                        title="Recorded Context",
                        goal="",
                        initial_responsible=responsible_descriptor(context_id),
                        initial_declarations=ContextDeclarations(),
                        parent_endpoint=responsible_descriptor(parent)
                        if parent is not None
                        else None,
                    ),
                    message_id=MessageId("provision-recorded"),
                    occurred_at=OccurredAt(1),
                ),
            )
        )
        if phase is ContextProvisioningPhase.INTENT:
            return
        await runtime.submit_instance(
            Command(
                command_id=CommandId("acknowledge"),
                name=ACKNOWLEDGE_CONTEXT,
                data=AcknowledgeContext(
                    context_id=context_id,
                    provisioning_message_id=MessageId("provision-recorded"),
                    opened_message_id=MessageId(opening),
                    message_id=MessageId("acknowledged"),
                    occurred_at=OccurredAt(2),
                ),
            )
        )
        if phase is ContextProvisioningPhase.DELETING:
            await runtime.submit_instance(
                Command(
                    command_id=CommandId("delete"),
                    name=MARK_CONTEXTS_DELETING,
                    data=MarkContextsDeleting(
                        context_ids=(context_id,),
                        message_id=MessageId("deleting"),
                        occurred_at=OccurredAt(3),
                    ),
                )
            )


def test_recorded_observe_refuses_a_deleting_context_before_its_bytes_are_removed(
    tmp_path, capsys
):
    root = tmp_path / "instance"
    seed_message_log(root, context_id="recorded-context", run_id="recorded-run")
    anyio.run(
        _commit_recorded_context_directory, root, ContextProvisioningPhase.DELETING
    )
    capsys.readouterr()
    assert (
        cli_entrypoint.main(
            [
                "--instance",
                str(root),
                "observe",
                "usage",
                "--context-id",
                "recorded-context",
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err.splitlines()[-1])["error"] == "context_deleted"


def test_recorded_observe_refuses_a_store_with_another_opening_acknowledgement(
    tmp_path, capsys
):
    root = tmp_path / "instance"
    seed_message_log(
        root,
        context_id="recorded-context",
        run_id="recorded-run",
        provisioning_message_id=MessageId("provision-recorded"),
    )
    anyio.run(
        _commit_recorded_context_directory,
        root,
        ContextProvisioningPhase.READY,
        MessageId("another-opening"),
    )
    capsys.readouterr()
    assert (
        cli_entrypoint.main(
            [
                "--instance",
                str(root),
                "observe",
                "usage",
                "--context-id",
                "recorded-context",
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err.splitlines()[-1])["error"] == "unavailable"


def test_recorded_observe_reads_while_execution_instance_is_owned(tmp_path, capsys):
    root = tmp_path / "instance"
    seed_message_log(
        root,
        context_id="recorded-context",
        run_id="recorded-run",
        provisioning_message_id=MessageId("provision-recorded"),
    )
    anyio.run(_commit_recorded_context_directory, root, ContextProvisioningPhase.READY)

    async def initialize_instance():
        traces = KernelTraceStore(resolve_trace_database_path(root))
        await traces.open()
        await traces.close()

    anyio.run(initialize_instance)
    database = resolve_trace_database_path(root)
    with closing(
        SQLiteRuntimeDiagnosticStore(database, retention_max_records=10)
    ) as diagnostics:
        diagnostics.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.WARNING,
                code=RuntimeDiagnosticCode.INFERENCE_RETRY,
                occurred_at=1,
                summary="Recorded retry",
                context_id=ContextId("recorded-context"),
                run_id=RunId("recorded-run"),
            )
        )
    with (
        InstanceLock(
            path=instance_lock_path(root),
            holder=InstanceLockHolder(
                pid=os.getpid(), started_at=1, runtime_id="resident"
            ),
        ),
        closing(sqlite3.connect(database)) as telemetry_writer,
    ):
        telemetry_writer.execute("BEGIN IMMEDIATE")
        for command in ("usage", "context", "trace"):
            selector = ["--trace-id", "missing"] if command == "trace" else []
            assert (
                cli_entrypoint.main(
                    [
                        "--instance",
                        str(root),
                        "observe",
                        command,
                        "--context-id",
                        "recorded-context",
                        *selector,
                    ]
                )
                == 0
            )
            payload = json.loads(capsys.readouterr().out)
            if command == "context":
                assert payload["context_id"] == "recorded-context"
            elif command == "usage":
                assert payload["summary"]["step_count"] == 0
            else:
                assert payload == []


class Reads(LongContextObservabilityReads):
    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        return (
            SpanRecord(
                span_id="span-recorded",
                trace_id=trace_id,
                parent_span_id=None,
                name="step",
                start_ns=0,
                end_ns=10_000_000,
                duration_ns=10_000_000,
                status_code="OK",
                status_message="",
                service_name="perdura",
                context_id=LONG_CONTEXT_ID,
                run_id=RunId("internal-execution"),
                attributes={
                    "perdura.step_id": "step-0",
                    "perdura.run_id": "internal-execution",
                },
            ),
        )

    async def run_spans(
        self, *, context_id: ContextId, run_id: RunId
    ) -> tuple[SpanRecord, ...]:
        return await self.trace_detail("trace-recorded")

    async def diagnostics(
        self, *, context_id: ContextId | None, run_id: RunId | None
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        if context_id != LONG_CONTEXT_ID or run_id is not None:
            raise LookupError("Unknown diagnostic owner")
        return (
            RuntimeDiagnosticRecord(
                diagnostic_id="retry-recorded",
                severity=RuntimeDiagnosticSeverity.WARNING,
                code=RuntimeDiagnosticCode.INFERENCE_RETRY,
                occurred_at=1,
                summary="Inference retry",
                context_id=LONG_CONTEXT_ID,
                step_id=StepId("run-0:step-0"),
                provider="anthropic",
                attempt=1,
                delay_ms=1000,
            ),
        )

    async def usage(
        self, *, context_id: ContextId | None, run_id: RunId | None
    ) -> UsageView:
        if context_id != LONG_CONTEXT_ID or run_id is not None:
            raise LookupError("Unknown usage owner")
        return UsageView(
            summary=UsageSummaryView(
                step_count=1,
                realized_hit_step_count=1,
                total_input_tokens=1000,
                total_cached_input_tokens=400,
                total_uncached_input_tokens=600,
                total_output_tokens=250,
                cache_hit_rate=0.4,
                total_cost=0.0123,
                cost_basis=CostBasis.PRICE_TABLE,
            )
        )


@dataclass
class Services:
    diagnostics: DiagnosticsQueries
    provider: ObservabilityQueryProvider


def _services() -> Services:
    provider = ObservabilityQueryProvider(
        Reads(long_context(runs=1, steps_per_run=2, messages_per_run=0))
    )
    return Services(DiagnosticsQueries(provider), provider)


async def test_context_matches_the_direct_native_provider_totals() -> None:
    services = _services()
    result = (
        (await services.diagnostics.context(call_context(), LONG_CONTEXT_ID))
        .unwrap()
        .root
    )
    direct = await services.provider.context_summary(LONG_CONTEXT_ID)
    assert result.usage.model_dump(mode="json") == direct.usage.model_dump(mode="json")
    assert result.tools.model_dump(mode="json") == direct.tools.model_dump(mode="json")


async def test_usage_preserves_the_provider_summary() -> None:
    result = (
        (await _services().diagnostics.usage(call_context(), LONG_CONTEXT_ID, None))
        .unwrap()
        .root
    )
    assert result.summary.model_dump(mode="json") == UsageView(
        summary=UsageSummaryView(
            step_count=1,
            realized_hit_step_count=1,
            total_input_tokens=1000,
            total_cached_input_tokens=400,
            total_uncached_input_tokens=600,
            total_output_tokens=250,
            cache_hit_rate=0.4,
            total_cost=0.0123,
            cost_basis=CostBasis.PRICE_TABLE,
        )
    ).summary.model_dump(mode="json")


def _context_payload() -> JsonObject:
    return {"kind": "context", "context_id": str(LONG_CONTEXT_ID)}


_TEST_INSTANCE_ROOT = Path("/tmp/perdura-observe-test-instance")


class _RecordedCompositions:
    def __init__(self, scope):
        self.scope = scope

    def resolve[Composition](
        self, reference: CliCompositionReference[Composition]
    ) -> Composition:
        if isinstance(self.scope, reference.interface):
            return self.scope
        raise AssertionError(f"Unexpected composition {reference}")


class _UnusedApplicationFactory:
    def open(self, **kwargs):
        raise AssertionError("Recorded observation opened the execution Host")

    def open_settings_command(self, **kwargs):
        raise AssertionError("Recorded observation opened the settings writer")


def _cli_dependencies(factory: _RecordedServicesScope) -> CliDependencies:
    return CliDependencies(
        build_provider_dependencies=_unused_provider_dependencies,
        application_factory=_UnusedApplicationFactory(),
        store_root=_TEST_INSTANCE_ROOT,
        instance_explicit=False,
        remote_client_factory=_UnusedRemoteClientFactory(),
        backend_server_state=build_local_only_backend_server_state(),
        compositions=_RecordedCompositions(factory),
    )


def _unused_provider_dependencies() -> CliProviderDependencies:
    raise AssertionError("build_provider_dependencies: unused by observe")


class _UnusedRemoteClientFactory:
    def connect(
        self, base_url: str, *, token_file: Path | None, instance_root: Path
    ) -> object:
        raise AssertionError("remote_client_factory.connect: unused by observe")


class _RecordedServicesScope:
    def __init__(self, services: Services) -> None:
        self._services = services

    def __call__(self, store_root: Path):
        return self

    async def __aenter__(self) -> Services:
        return self._services

    async def __aexit__(self, *exc_info: object) -> None:
        return None


@pytest.mark.asyncio
async def test_open_and_dispatch_returns_the_recorded_context_view(capsys) -> None:
    services = _services()
    factory = _RecordedServicesScope(services)
    dependencies = _cli_dependencies(factory)

    exit_code = await anyio.to_thread.run_sync(
        lambda: context_command(
            _RootContext(dependencies), context_id=str(LONG_CONTEXT_ID)
        )
    )
    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["context_id"] == str(LONG_CONTEXT_ID)


def test_run_observability_query_prints_only_the_json_result_to_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`cli_output_contract`: stdout carries exactly one JSON result; no
    prose, no progress text."""

    services = _services()
    factory = _RecordedServicesScope(services)
    dependencies = _cli_dependencies(factory)

    exit_code = context_command(
        _RootContext(dependencies), context_id=str(LONG_CONTEXT_ID)
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    printed = json.loads(captured.out)
    assert printed["context_id"] == str(LONG_CONTEXT_ID)


def test_run_observability_query_reports_failure_on_stderr_with_empty_stdout(
    capsys,
) -> None:
    services = _services()
    diagnostics = MagicMock(spec=DiagnosticsQueries)
    diagnostics.context = AsyncMock(
        return_value=Failure(
            NotFoundBoundaryError(problem=BoundaryProblem(message="fixture refusal"))
        )
    )
    dependencies = _cli_dependencies(
        _RecordedServicesScope(Services(diagnostics, services.provider))
    )
    exit_code = context_command(
        _RootContext(dependencies), context_id=str(LONG_CONTEXT_ID)
    )
    assert exit_code != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)


class _RootContext:
    """A minimal stand-in for `typer.Context.find_root()`'s return value."""

    def __init__(self, obj: object) -> None:
        self.obj = obj

    def find_root(self) -> _RootContext:
        return self


def test_context_command_reads_the_context_totals(
    capsys: pytest.CaptureFixture[str],
) -> None:
    services = _services()
    dependencies = _cli_dependencies(_RecordedServicesScope(services))

    exit_code = context_command(
        _RootContext(dependencies),
        context_id=str(LONG_CONTEXT_ID),
    )

    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["context_id"] == str(LONG_CONTEXT_ID)


def test_usage_command_reads_the_context_totals(
    capsys: pytest.CaptureFixture[str],
) -> None:
    services = _services()
    dependencies = _cli_dependencies(_RecordedServicesScope(services))

    exit_code = usage_command(
        _RootContext(dependencies),
        context_id=str(LONG_CONTEXT_ID),
    )

    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["summary"]["total_input_tokens"] == 1000
    assert printed["summary"]["total_cost"] == 0.0123


def test_trace_command_wires_trace_id_into_the_query(
    capsys: pytest.CaptureFixture[str],
) -> None:
    services = _services()
    dependencies = _cli_dependencies(_RecordedServicesScope(services))

    exit_code = trace_command(
        _RootContext(dependencies),
        trace_id="trace-recorded",
        context_id=str(LONG_CONTEXT_ID),
    )

    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out)
    assert len(printed) == 1
    assert printed[0]["trace_id"] == "trace-recorded"


def test_observe_cli_projects_context_usage_and_trace_without_execution_selectors() -> (
    None
):
    dependencies = _cli_dependencies(_RecordedServicesScope(_services()))
    runner = CliRunner()
    for command, selection in (
        ("context", []),
        ("usage", []),
        ("trace", ["--trace-id", "trace-recorded"]),
    ):
        result = runner.invoke(
            observe_app,
            [command, "--context-id", str(LONG_CONTEXT_ID), *selection],
            obj=dependencies,
        )
        assert result.exit_code == 0, result.output
        dashboard_only_execution_key = "internal-execution"
        assert dashboard_only_execution_key not in result.stdout
        rejected = runner.invoke(
            observe_app,
            [
                command,
                "--context-id",
                str(LONG_CONTEXT_ID),
                *selection,
                "--run-id",
                "internal-execution",
            ],
            obj=dependencies,
        )
        assert rejected.exit_code == 2
