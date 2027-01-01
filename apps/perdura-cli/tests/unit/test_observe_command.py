"""CLI observations reuse the native operator diagnostic computation."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_store import CONTEXT
from helpers.instance_administration import open_instance_administration
from helpers.lived_context import open_lived_context
from helpers.long_context_reads import call_context
from perdura import __main__ as cli_entrypoint
from perdura.abi.json import JsonObject
from perdura.abi.observability import (
    SpanRecord,
    StoreBytesView,
    UsageSummaryView,
    UsageView,
)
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
from perdura.cli.composition import observe_commands
from perdura.cli.composition.observe_commands import (
    context_command,
    observe_app,
    trace_command,
    usage_command,
)
from perdura.cli.context import CliDependencies, CliProviderDependencies
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    RuntimeDiagnosticFileStore,
    resolve_runtime_diagnostic_file_path,
)
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.instance.context_provisioning import (
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.context_provisioning_commands import (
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
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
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
                            instructions="",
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
                        instructions="",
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

    diagnostic_file = resolve_runtime_diagnostic_file_path(root)
    with closing(
        RuntimeDiagnosticFileStore(diagnostic_file, retention_max_records=10)
    ) as diagnostics:
        diagnostics.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.WARNING,
                code=RuntimeDiagnosticCode.INFERENCE_RETRY,
                occurred_at=1,
                summary="Recorded retry",
                context_id=ContextId("recorded-context"),
                inference_id=InferenceAddress("recorded-run"),
            )
        )
    with InstanceLock(
        path=instance_lock_path(root),
        holder=InstanceLockHolder(pid=os.getpid(), started_at=1, runtime_id="resident"),
    ):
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
                assert payload["summary"]["model_call_count"] == 0
            else:
                assert payload == []


async def _lived(path: Path) -> None:
    """One Inference that ran two codes."""

    context = await open_lived_context(path)
    try:
        inference = await context.answers(await context.hears("Request"))
        for code in ("first", "second"):
            await context.ends(await context.runs(code, inference))
    finally:
        await context.close()


class Reads:
    """One stored Context and the telemetry recorded beside it."""

    def __init__(self, path: Path) -> None:
        self.path = path

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        if context_id != CONTEXT:
            raise LookupError("Unknown Context")
        return await anyio.to_thread.run_sync(
            read_context_rows, self.path, context_id, question
        )

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        del context_id
        empty = StoreBytesView(bytes=0, sampled_at="2026-01-01T00:00:00Z")
        return empty, empty, 1

    async def inference_diagnostics(
        self, **_asked: object
    ) -> dict[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]:
        return {}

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
                context_id=CONTEXT,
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
        if context_id != CONTEXT or run_id is not None:
            raise LookupError("Unknown diagnostic owner")
        return (
            RuntimeDiagnosticRecord(
                diagnostic_id="retry-recorded",
                severity=RuntimeDiagnosticSeverity.WARNING,
                code=RuntimeDiagnosticCode.INFERENCE_RETRY,
                occurred_at=1,
                summary="Inference retry",
                context_id=CONTEXT,
                code_run_id="run-0:step-0",
                provider="anthropic",
                attempt=1,
                delay_ms=1000,
            ),
        )

    async def model_prices(self) -> ModelPrices:
        return ModelPrices()

    async def usage(
        self, *, context_id: ContextId | None, inference_id: InferenceAddress | None
    ) -> UsageView:
        if context_id != CONTEXT or inference_id is not None:
            raise LookupError("Unknown usage owner")
        return UsageView(
            summary=UsageSummaryView(
                model_call_count=1,
                cache_hit_count=1,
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


@pytest.fixture
def services(tmp_path: Path) -> Services:
    path = tmp_path / "domain.db"
    anyio.run(_lived, path)
    provider = ObservabilityQueryProvider(Reads(path))
    return Services(DiagnosticsQueries(provider), provider)


async def test_context_matches_the_direct_native_provider_totals(
    services: Services,
) -> None:
    result = (await services.diagnostics.context(call_context(), CONTEXT)).unwrap().root
    direct = await services.provider.context_summary(CONTEXT)
    assert result.usage.model_dump(mode="json") == direct.usage.model_dump(mode="json")
    assert result.operations.model_dump(mode="json") == direct.operations.model_dump(
        mode="json"
    )


async def test_usage_preserves_the_provider_summary(services: Services) -> None:
    result = (
        (await services.diagnostics.usage(call_context(), CONTEXT, None)).unwrap().root
    )
    assert result.summary.model_dump(mode="json") == UsageView(
        summary=UsageSummaryView(
            model_call_count=1,
            cache_hit_count=1,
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
    return {"kind": "context", "context_id": str(CONTEXT)}


_TEST_INSTANCE_ROOT = Path("/tmp/perdura-observe-test-instance")


class _UnusedApplicationFactory:
    def open(self, **kwargs):
        raise AssertionError("Recorded observation opened the execution Host")

    def open_settings_command(self, **kwargs):
        raise AssertionError("Recorded observation opened the settings writer")


def _cli_dependencies(
    monkeypatch: pytest.MonkeyPatch, factory: _RecordedServicesScope
) -> CliDependencies:
    monkeypatch.setattr(observe_commands, "open_recorded_diagnostics", factory)
    return CliDependencies(
        build_provider_dependencies=_unused_provider_dependencies,
        application_factory=_UnusedApplicationFactory(),
        store_root=_TEST_INSTANCE_ROOT,
        instance_explicit=False,
        remote_client_factory=_UnusedRemoteClientFactory(),
        backend_server_state=build_local_only_backend_server_state(),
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
async def test_open_and_dispatch_returns_the_recorded_context_view(
    services: Services, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    factory = _RecordedServicesScope(services)
    dependencies = _cli_dependencies(monkeypatch, factory)

    exit_code = await anyio.to_thread.run_sync(
        lambda: context_command(_RootContext(dependencies), context_id=str(CONTEXT))
    )
    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["context_id"] == str(CONTEXT)


def test_run_observability_query_prints_only_the_json_result_to_stdout(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`cli_output_contract`: stdout carries exactly one JSON result; no
    prose, no progress text."""

    factory = _RecordedServicesScope(services)
    dependencies = _cli_dependencies(monkeypatch, factory)

    exit_code = context_command(_RootContext(dependencies), context_id=str(CONTEXT))

    assert exit_code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    printed = json.loads(captured.out)
    assert printed["context_id"] == str(CONTEXT)


def test_run_observability_query_reports_failure_on_stderr_with_empty_stdout(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    diagnostics = MagicMock(spec=DiagnosticsQueries)
    diagnostics.context = AsyncMock(
        return_value=Failure(
            NotFoundBoundaryError(problem=BoundaryProblem(message="fixture refusal"))
        )
    )
    dependencies = _cli_dependencies(
        monkeypatch, _RecordedServicesScope(Services(diagnostics, services.provider))
    )
    exit_code = context_command(_RootContext(dependencies), context_id=str(CONTEXT))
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
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dependencies = _cli_dependencies(monkeypatch, _RecordedServicesScope(services))

    exit_code = context_command(
        _RootContext(dependencies),
        context_id=str(CONTEXT),
    )

    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["context_id"] == str(CONTEXT)


def test_usage_command_reads_the_context_totals(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dependencies = _cli_dependencies(monkeypatch, _RecordedServicesScope(services))

    exit_code = usage_command(
        _RootContext(dependencies),
        context_id=str(CONTEXT),
    )

    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["summary"]["total_input_tokens"] == 1000
    assert printed["summary"]["total_cost"] == 0.0123


def test_trace_command_wires_trace_id_into_the_query(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dependencies = _cli_dependencies(monkeypatch, _RecordedServicesScope(services))

    exit_code = trace_command(
        _RootContext(dependencies),
        trace_id="trace-recorded",
        context_id=str(CONTEXT),
    )

    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out)
    assert len(printed) == 1
    assert printed[0]["trace_id"] == "trace-recorded"
    # A span an execution recorded as a Step reads as the CodeRun it was.
    assert printed[0]["name"] == "code_run"
    assert printed[0]["code_run_id"] == "step-0"


def test_observe_cli_projects_context_usage_and_trace_without_execution_selectors(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dependencies = _cli_dependencies(monkeypatch, _RecordedServicesScope(services))
    runner = CliRunner()
    for command, selection in (
        ("context", []),
        ("usage", []),
        ("trace", ["--trace-id", "trace-recorded"]),
    ):
        result = runner.invoke(
            observe_app,
            [command, "--context-id", str(CONTEXT), *selection],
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
                str(CONTEXT),
                *selection,
                "--run-id",
                "internal-execution",
            ],
            obj=dependencies,
        )
        assert rejected.exit_code == 2


async def _commit_ready_contexts(root: Path, context_ids: tuple[str, ...]) -> None:
    async with open_instance_administration(root) as runtime:
        for index, raw_id in enumerate(context_ids):
            cid = ContextId(raw_id)
            parent = None if index == 0 else ContextId(context_ids[0])
            layer = AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE
            await runtime.submit_instance(
                Command(
                    command_id=CommandId(f"provision-{raw_id}"),
                    name=PROVISION_CONTEXT,
                    data=ProvisionContext(
                        intent=ContextProvisioningIntent(
                            context_id=cid,
                            parent_context_id=parent,
                            layer=layer,
                            operation_id=OperationId(f"provision-{raw_id}"),
                            title=raw_id,
                            instructions="",
                            initial_responsible=responsible_descriptor(cid),
                            initial_declarations=ContextDeclarations(),
                            parent_endpoint=responsible_descriptor(parent)
                            if parent is not None
                            else None,
                        ),
                        message_id=MessageId(f"provision-{raw_id}"),
                        occurred_at=OccurredAt(index * 2),
                    ),
                )
            )
            await runtime.submit_instance(
                Command(
                    command_id=CommandId(f"ack-{raw_id}"),
                    name=ACKNOWLEDGE_CONTEXT,
                    data=AcknowledgeContext(
                        context_id=cid,
                        provisioning_message_id=MessageId(f"provision-{raw_id}"),
                        opened_message_id=MessageId(f"opened-{raw_id}"),
                        message_id=MessageId(f"ready-{raw_id}"),
                        occurred_at=OccurredAt(index * 2 + 1),
                    ),
                )
            )


def test_observe_wakes_and_maintenance_name_a_damaged_context_and_show_the_rest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "instance"
    seed_message_log(root, context_id="healthy-context", run_id="run-healthy")
    seed_message_log(root, context_id="damaged-context", run_id="run-damaged")
    anyio.run(_commit_ready_contexts, root, ("healthy-context", "damaged-context"))
    damaged_db = context_store_path(root, ContextId("damaged-context"))
    with closing(sqlite3.connect(damaged_db)) as database:
        database.execute(
            "UPDATE object SET body = ? WHERE kind = 'context'",
            (b"corrupted-not-valid",),
        )
        database.commit()

    for report in ("wakes", "maintenance"):
        capsys.readouterr()
        assert cli_entrypoint.main(["--instance", str(root), "observe", report]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["unavailable_context_ids"] == ["damaged-context"]
        assert "rows" in payload

        capsys.readouterr()
        assert (
            cli_entrypoint.main(
                [
                    "--instance",
                    str(root),
                    "observe",
                    report,
                    "--context-id",
                    "damaged-context",
                ]
            )
            == 2
        )
        captured = capsys.readouterr()
        assert captured.out == ""
        error = json.loads(captured.err.splitlines()[-1])
        assert error["error"] == "report_unavailable"
        assert "damaged-context" in error["message"]
