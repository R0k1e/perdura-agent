"""Context owner faults and cancellation fence replaceable Python execution."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from time import time
from zipfile import ZipFile

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import build_native_execution_supervisor
from helpers.python_values import python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.diagnostics.bundle import write_inference_diagnostic_bundle
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    RunActivation,
    StepExecutionReport,
)
from perdura.kernel.execution.models import (
    CancellationMode,
    StepCompletedExit,
    StepExitKind,
    StepOutput,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.commands import CancelRun, RunContinue, StartStep
from perdura.kernel.run.definitions import CANCEL_RUN, START_STEP
from perdura.kernel.run.interrupted_step_recovery import plan_interrupted_step_recovery
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:owner-recovery"),
    )


async def _admit(opened: NativeExternalRuns) -> tuple[ContextId, RunId]:
    response = await opened.client.post(
        "/api/v1/contexts",
        headers={"Idempotency-Key": "owner-recovery"},
        json={
            "instructions": "Recover execution",
            "spec": {
                "model_id": "model",
                "mcp_servers": [],
                "sandbox": "workspace-write",
            },
        },
    )
    assert response.status_code == 200, response.text
    owner = ContextId(response.json()["context_id"])
    await opened.conversation.dispatch_pending_context_conversation(owner)
    state = await opened.contexts.snapshot(owner)
    (execution,) = state.runs
    assert execution.phase is RunPhase.QUEUED
    assert state.record.instructions == "Recover execution"
    return owner, execution.invocation.run_id


class _Executor:
    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.calls: list[ExecuteCommittedStep] = []
        self.started = anyio.Event()
        self.release = anyio.Event()
        self.closed = anyio.Event()
        self.close_calls = 0

    async def execute(
        self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
    ) -> StepExecutionReport:
        self.calls.append(directive)
        self.started.set()
        await self.release.wait()
        if self.failure is not None:
            raise self.failure
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("recovered")),
            ),
            transition=RunContinue(),
        )

    async def close(self) -> None:
        self.close_calls += 1
        self.closed.set()


class _Factory:
    def __init__(self, executor: _Executor) -> None:
        self.executor = executor
        self.activations: list[RunActivation] = []

    @asynccontextmanager
    async def __call__(
        self, *, activation: RunActivation, filesystem: ContextFilesystemProjection
    ) -> AsyncIterator[PythonRuntimeActor]:
        self.activations.append(activation)
        async with PythonRuntimeActor.running(
            executor=self.executor, mailbox_capacity=1, clock=lambda: OccurredAt(time())
        ) as actor:
            yield actor


async def _completed(run: RunRecord) -> None:
    return None


def _cancel(owner: ContextId, run_id: RunId) -> Command:
    return Command(
        command_id=CommandId("cancel-run"),
        name=CANCEL_RUN,
        data=CancelRun(
            context_id=owner,
            run_id=run_id,
            mode=CancellationMode.HARD,
            message_id=MessageId("cancel-run"),
            occurred_at=OccurredAt(time()),
            source=_source(),
        ),
    )


@pytest.mark.anyio
async def test_stale_step_continuation_after_hard_cancel_is_ignored(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)
        executor = _Executor()
        factory = _Factory(executor)
        async with build_native_execution_supervisor(
            opened.contexts, tmp_path, factory, _completed, owner=owner
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
            directive = executor.calls[0]
            stale = Command(
                command_id=CommandId("stale-continuation"),
                name=START_STEP,
                data=StartStep(
                    context_id=owner,
                    run_id=run_id,
                    step_id=StepId("stale-step"),
                    seq=StepSeq(1),
                    attempt=directive.attempt,
                    inbox_message_ids=(),
                    message_id=MessageId("stale-step-started"),
                    occurred_at=directive.occurred_at,
                    source=_source(),
                ),
            )
            await opened.commands.submit(
                owner, _cancel(owner, run_id), deadline=actor_test_deadline()
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.closed.wait()
            cancelled = await opened.contexts.snapshot(owner)
            assert cancelled.run(run_id).phase is RunPhase.CANCELLED
            with pytest.raises(ValueError):
                await opened.commands.submit(
                    owner, stale, deadline=actor_test_deadline()
                )
            assert await opened.contexts.snapshot(owner) == cancelled
            assert len(executor.calls) == 1
            assert executor.close_calls == 1


@pytest.mark.anyio
async def test_job_fault_closes_children_then_recovery_waits_for_a_committed_step(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)
        executor = _Executor()
        factory = _Factory(executor)
        async with build_native_execution_supervisor(
            opened.contexts, tmp_path, factory, _completed, owner=owner
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
            before = await opened.contexts.snapshot(owner)
            step_id = executor.calls[0].step_id
            with sqlite_transaction(context_store_path(tmp_path, owner)) as connection:
                connection.execute(
                    "CREATE TRIGGER reject_actor_state_root BEFORE UPDATE ON actor_state_root BEGIN SELECT RAISE(ABORT, 'injected owner commit failure'); END"
                )
            with pytest.raises(ActorFaultedError):
                await opened.commands.submit(
                    owner, _cancel(owner, run_id), deadline=actor_test_deadline()
                )
            with pytest.raises(ContextRuntimeUnavailableError):
                await opened.contexts.snapshot(owner)
            executor.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.closed.wait()
            assert len(executor.calls) == 1
            assert executor.close_calls == 1
            with pytest.raises(RuntimeError, match="Context execution failed"):
                await execution.stop(owner)
            with sqlite_transaction(context_store_path(tmp_path, owner)) as connection:
                connection.execute("DROP TRIGGER reject_actor_state_root")
    async with native_external_runs(tmp_path, recover=True) as reopened:
        recovered = await reopened.contexts.snapshot(owner)
        assert recovered == before
        commands = plan_interrupted_step_recovery(
            recovered,
            recovered_by=RuntimeComponentId("test:recovery"),
            occurred_at=OccurredAt(time()),
        )
        assert len(commands) == 1
        recovery_command = commands[0]
        receipt = await reopened.commands.submit(
            owner, recovery_command, deadline=actor_test_deadline()
        )
        settled = await reopened.contexts.snapshot(owner)
        recovered_step = settled.step(step_id)
        terminal = recovered_step.terminal
        assert terminal is not None
        assert terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        assert receipt.first_position == before.log_position + 1
        assert receipt.last_position == settled.log_position
        assert receipt.message_ids == (recovered_step.terminal_message_id,)
        # The faulted Step's code never began, so its execution continues
        # with a fresh Step rather than failing.
        assert terminal.interrupted_before_code
        recovered_execution = settled.run(run_id)
        assert recovered_execution.phase is RunPhase.RUNNING
        assert recovered_execution.failure_claim_origin is None
        assert recovered_execution.error is None
        assert (
            await reopened.commands.submit(
                owner, recovery_command, deadline=actor_test_deadline()
            )
            == receipt
        )
        assert await reopened.contexts.snapshot(owner) == settled
        assert (
            plan_interrupted_step_recovery(
                settled,
                recovered_by=RuntimeComponentId("test:second-recovery"),
                occurred_at=OccurredAt(time()),
            )
            == ()
        )
        assert len(factory.activations) == 1
        assert len(executor.calls) == 1
    async with native_external_runs(tmp_path, recover=True) as reopened:
        assert await reopened.contexts.snapshot(owner) == settled


@pytest.mark.anyio
async def test_diagnosis_archive_contains_the_recorded_internal_failure(
    tmp_path: Path,
) -> None:
    settled = anyio.Event()
    completed: list[RunRecord] = []

    reason = "The test executor could not deserialize its input"
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)

        async def on_completed(run: RunRecord) -> None:
            if run.invocation.run_id == run_id and not settled.is_set():
                completed.append(run)
                settled.set()

        executor = _Executor(ValueError(reason))
        executor.release.set()
        async with build_native_execution_supervisor(
            opened.contexts, tmp_path, _Factory(executor), on_completed, owner=owner
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await settled.wait()

    (failed_run,) = completed
    assert failed_run.phase is RunPhase.FAILED
    assert failed_run.error is not None
    summary = failed_run.error.developer.summary
    assert "ValueError" in summary and reason in summary
    archive = tmp_path / "diagnosis.zip"
    await anyio.to_thread.run_sync(
        write_inference_diagnostic_bundle,
        tmp_path,
        owner,
        InferenceAddress(run_id),
        archive,
    )
    with ZipFile(archive) as export:
        manifest = json.loads(export.read("manifest.json"))
        messages = [
            json.loads(line) for line in export.read("messages.jsonl").splitlines()
        ]
    assert manifest["context_id"] == owner
    assert manifest["run_id"] == run_id
    failure_records = (
        transition["error"]["developer"]["summary"]
        for message in messages
        if (transition := message["message"]["data"].get("transition"))
        and transition.get("error")
    )
    assert summary in failure_records


pytestmark = [
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]
