"""A faulted Context owner fences native code and preserves its proven failure."""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from pathlib import Path
from zipfile import ZipFile

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import (
    CallbackCodeRuns,
    build_native_execution_supervisor,
)
from helpers.python_values import encoded_python_value
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticCode
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.diagnostics.bundle import write_run_diagnostic_bundle
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.runtime.context_execution import ExecuteCodeRun
from perdura.infra.runtime.context_observer_supervisor import ObserverRestartPolicy
from perdura.infra.telemetry.runtime_diagnostics import SQLiteRuntimeDiagnosticStore
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    ClaimCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    ContextInferenceOrigin,
)
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    RunId,
    RuntimeComponentId,
)

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:owner-recovery"),
)
_CODE_ID = CodeRunId("owner-code")

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]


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


async def _wait(
    opened: NativeExternalRuns,
    owner: ContextId,
    predicate: Callable[[ContextState], bool],
) -> ContextState:
    subscription = opened.contexts.subscribe(owner)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                state = await opened.contexts.snapshot(owner)
                if predicate(state):
                    return state
                await subscription.receive()
    finally:
        await subscription.aclose()


async def _submit_code(opened: NativeExternalRuns, owner: ContextId) -> None:
    await opened.commands.submit(
        owner,
        Command(
            command_id=CommandId("submit-owner-code"),
            name=SUBMIT_CODE_RUN,
            data=SubmitCodeRun(
                message_id=MessageId("owner-code-submitted"),
                occurred_at=opened.instance.command_time(),
                source=_SOURCE,
                submission=CodeRunSubmission(
                    code_run_id=_CODE_ID,
                    context_id=owner,
                    canonical_code="42",
                    inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                ),
            ),
        ),
        deadline=actor_test_deadline(),
    )


class _ControlledExecution:
    """The supervisor owns this native execution port and closes it on exit."""

    def __init__(self) -> None:
        self.calls: list[CodeRunClaim] = []
        self.started = anyio.Event()
        self.release = anyio.Event()
        self.closed = anyio.Event()
        self.close_calls = 0

    @asynccontextmanager
    async def runtime(
        self,
        submission: CodeRunSubmission,
        *,
        file_policy: CurrentFilePolicy,
    ) -> AsyncIterator[ExecuteCodeRun]:
        assert submission.context_id == file_policy.context_id
        cancelled: list[CodeRunClaim] = []
        release = self.release

        class Port(CallbackCodeRuns):
            async def cancel(self, claim: CodeRunClaim) -> None:
                await super().cancel(claim)
                cancelled.append(claim)
                release.set()

        async def execute(
            _submission: CodeRunSubmission, claim: CodeRunClaim
        ) -> CodeRunSettlement:
            self.calls.append(claim)
            self.started.set()
            await self.release.wait()
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.CANCELLED
                if claim in cancelled
                else CodeRunOutcome.SUCCEEDED,
            )

        try:
            yield Port(execute)
        finally:
            self.close_calls += 1
            self.closed.set()


async def _completed(_run: RunRecord) -> None:
    pass


def _cancel(
    owner: ContextId, state: ContextState, opened: NativeExternalRuns
) -> Command:
    return Command(
        command_id=CommandId("cancel-code"),
        name=CONTROL_CONTEXT,
        data=ControlContext(
            context_id=owner,
            expected_revision=state.record.control_revision,
            action=ContextControlAction.CANCEL,
            message_id=MessageId("cancel-code"),
            occurred_at=opened.instance.command_time(),
            source=_SOURCE,
        ),
    )


async def test_stale_code_claim_after_operator_cancel_is_refused(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)
        executor = _ControlledExecution()
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            _completed,
            owner=owner,
            code_runtime_factory=executor.runtime,
        ) as execution:
            try:
                await execution.start(owner)
                await _wait(
                    opened,
                    owner,
                    lambda state: state.run(run_id).phase is RunPhase.SUCCEEDED,
                )
                await _submit_code(opened, owner)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await executor.started.wait()
                running = await opened.contexts.snapshot(owner)
                (claim,) = running.code_runs.running
                await opened.commands.submit(
                    owner,
                    _cancel(owner, running, opened),
                    deadline=actor_test_deadline(),
                )
                cancelled = await _wait(
                    opened, owner, lambda state: bool(state.code_runs.settled)
                )
                (settlement,) = cancelled.code_runs.settled
                assert settlement.claim == claim
                assert settlement.outcome is CodeRunOutcome.CANCELLED
                stale_id = MessageId("stale-code-claim")
                stale = Command(
                    command_id=CommandId("stale-code-claim"),
                    name=CLAIM_CODE_RUN,
                    data=ClaimCodeRun(
                        claim=claim.model_copy(update={"claim_id": stale_id}),
                        message_id=stale_id,
                        occurred_at=opened.instance.command_time(),
                        source=_SOURCE,
                    ),
                )
                with pytest.raises(ValueError):
                    await opened.commands.submit(
                        owner, stale, deadline=actor_test_deadline()
                    )
                assert await opened.contexts.snapshot(owner) == cancelled
                assert executor.calls == [claim]
            finally:
                executor.release.set()
        assert executor.close_calls == 1


async def test_context_owner_fault_fences_code_and_recovers_its_claim_once(
    tmp_path: Path,
) -> None:
    executor = _ControlledExecution()
    with closing(
        SQLiteRuntimeDiagnosticStore(
            tmp_path / "execution-faults.db", retention_max_records=20
        )
    ) as diagnostics:
        async with native_external_runs(tmp_path) as opened:
            owner, run_id = await _admit(opened)
            sibling = opened.instance.state.contexts.personal_context_id
            assert sibling is not None and sibling != owner
            async with build_native_execution_supervisor(
                opened.contexts,
                tmp_path,
                _completed,
                owner=owner,
                code_runtime_factory=executor.runtime,
                diagnostics=diagnostics,
                restart_policy=ObserverRestartPolicy(
                    attempts=0, first_delay_seconds=0.01, stable_seconds=300
                ),
            ) as execution:
                try:
                    await execution.start(owner)
                    await _wait(
                        opened,
                        owner,
                        lambda state: state.run(run_id).phase is RunPhase.SUCCEEDED,
                    )
                    await _submit_code(opened, owner)
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await executor.started.wait()
                    before = await opened.contexts.snapshot(owner)
                    (claim,) = before.code_runs.running
                    with sqlite_transaction(
                        context_store_path(tmp_path, owner)
                    ) as connection:
                        connection.execute(
                            "CREATE TRIGGER reject_actor_state_root BEFORE UPDATE ON actor_state_root BEGIN SELECT RAISE(ABORT, 'injected owner commit failure'); END"
                        )
                    try:
                        with pytest.raises(ActorFaultedError):
                            await opened.commands.submit(
                                owner,
                                _cancel(owner, before, opened),
                                deadline=actor_test_deadline(),
                            )
                        with pytest.raises(ContextRuntimeUnavailableError):
                            await opened.contexts.snapshot(owner)
                        assert (
                            await opened.contexts.snapshot(sibling)
                        ).record.context_id == sibling
                        executor.release.set()
                        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                            await executor.closed.wait()
                            while not diagnostics.list_records(context_id=owner):
                                await anyio.sleep(0.02)
                        (fault,) = diagnostics.list_records(context_id=owner)
                        assert (
                            fault.code is RuntimeDiagnosticCode.CONTEXT_EXECUTION_FAILED
                        )
                        assert executor.calls == [claim]
                        assert executor.close_calls == 1
                        with pytest.raises(
                            RuntimeError, match="Context execution is unavailable"
                        ):
                            await execution.start(owner)
                    finally:
                        with sqlite_transaction(
                            context_store_path(tmp_path, owner)
                        ) as connection:
                            connection.execute("DROP TRIGGER reject_actor_state_root")
                finally:
                    executor.release.set()

    async def forbidden_replay(
        submission: CodeRunSubmission, active: CodeRunClaim
    ) -> CodeRunSettlement:
        pytest.fail(
            f"Interrupted native code was dispatched again: {submission.code_run_id}, {active.claim_id}"
        )

    async with native_external_runs(tmp_path, recover=True) as reopened:
        assert await reopened.contexts.snapshot(owner) == before
        async with build_native_execution_supervisor(
            reopened.contexts,
            tmp_path,
            _completed,
            owner=owner,
            execute_code=forbidden_replay,
        ) as execution:
            await execution.start(owner)
            settled = await _wait(
                reopened, owner, lambda state: bool(state.code_runs.settled)
            )
            (recovered,) = settled.code_runs.settled
            assert recovered.claim == claim
            assert recovered.outcome is CodeRunOutcome.INTERRUPTED
            assert settled.log_position > before.log_position
            assert not settled.code_runs.running
            assert not settled.code_runs.pending
    async with native_external_runs(tmp_path, recover=True) as reopened:
        async with build_native_execution_supervisor(
            reopened.contexts,
            tmp_path,
            _completed,
            owner=owner,
            execute_code=forbidden_replay,
        ) as execution:
            await execution.start(owner)
            assert await reopened.contexts.snapshot(owner) == settled


async def test_diagnosis_archive_contains_the_recorded_internal_failure(
    tmp_path: Path,
) -> None:
    settled = anyio.Event()
    completed: list[RunRecord] = []
    reason = "The test executor could not deserialize its input"

    async def fail_inference(
        _state: ContextState, _run: RunRecord, _origin: ContextInferenceOrigin
    ) -> None:
        raise ValueError(reason)

    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit(opened)

        async def on_completed(run: RunRecord) -> None:
            if run.invocation.run_id == run_id and not settled.is_set():
                completed.append(run)
                settled.set()

        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            on_completed,
            owner=owner,
            execute_inference=fail_inference,
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await settled.wait()

    (failed_run,) = completed
    assert failed_run.phase is RunPhase.FAILED
    assert failed_run.error is not None
    assert failed_run.error.category is ErrorCategory.EXECUTION_FAILED
    summary = failed_run.error.developer.summary
    assert reason in summary
    archive = tmp_path / "diagnosis.zip"
    await anyio.to_thread.run_sync(
        write_run_diagnostic_bundle, tmp_path, owner, run_id, archive
    )
    with ZipFile(archive) as export:
        manifest = json.loads(export.read("manifest.json"))
        messages = [
            json.loads(line) for line in export.read("messages.jsonl").splitlines()
        ]
    assert manifest["context_id"] == owner
    assert manifest["run_id"] == run_id
    (failure_record,) = (
        message["message"]["data"]["run"]
        for message in messages
        if message["message"]["message_name"] == "run.failed"
    )
    assert failure_record["invocation"]["run_id"] == run_id
    assert failure_record["error"]["category"] == ErrorCategory.EXECUTION_FAILED.value
    assert failure_record["error"]["developer"]["summary"] == summary
