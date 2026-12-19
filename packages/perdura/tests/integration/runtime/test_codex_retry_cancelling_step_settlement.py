"""A sanitized provider failure settles a cancelling Run once after reply loss."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_external_runs import native_external_runs
from helpers.native_run_execution import build_native_execution_supervisor
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    RunActivation,
    StepExecutionReport,
)
from perdura.kernel.execution.models import (
    CancellationMode,
    ErrorCategory,
    StepError,
    StepErroredExit,
    StepExitKind,
    StepTerminalKind,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.commands import CancelRun, RunFail
from perdura.kernel.run.definitions import CANCEL_RUN, RECORD_STEP_EXIT
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

_RAW_UPSTREAM = "server_error request-id-upstream-only"
_SANITIZED_SUMMARY = "Model inference failed after provider reliability processing"


class _ExhaustedExecutor:
    def __init__(self) -> None:
        self.calls = 0
        self.started = anyio.Event()
        self.release = anyio.Event()

    async def execute(
        self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
    ) -> StepExecutionReport:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return StepExecutionReport(
            exit=StepErroredExit(
                kind=StepExitKind.ERROR,
                error=StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary=_SANITIZED_SUMMARY),
                    agent_sentence=_SANITIZED_SUMMARY,
                    location="LiveAgentStepExecution.run.decision",
                ),
            ),
            transition=RunFail(
                error=RunFailure(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary=_SANITIZED_SUMMARY),
                    agent_sentence=_SANITIZED_SUMMARY,
                    exit_code=1,
                ),
                origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
            ),
        )

    async def close(self) -> None:
        return None


class _LostExitReply:
    def __init__(self, contexts: ContextSupervisor) -> None:
        self.contexts = contexts
        self.calls: list[Command] = []
        self.receipts: list[AppendReceipt] = []

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return await self.contexts.snapshot(context_id)

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        return self.contexts.subscribe(context_id)

    def artifacts_for(self, context_id: ContextId) -> ContextActorArtifacts:
        return self.contexts.artifacts_for(context_id)

    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self.contexts.read_command_receipt(context_id, command_id)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        if command.name == RECORD_STEP_EXIT:
            self.calls.append(command)
        receipt = await self.contexts.submit(context_id, command, deadline=deadline)
        if command.name == RECORD_STEP_EXIT:
            self.receipts.append(receipt)
            if len(self.calls) == 1:
                raise TimeoutError("Committed exit reply was lost")
        return receipt


@pytest.mark.anyio
async def test_exhausted_codex_failure_settles_cancelling_step_once_after_response_loss(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "native-budget-settlement"},
            json={
                "instructions": "Settle one step",
                "spec": {
                    "model_id": "model",
                    "mcp_servers": [],
                    "sandbox": "workspace-write",
                },
            },
        )
        assert response.status_code == 200, response.text
        context_id = ContextId(response.json()["context_id"])
        await opened.conversation.dispatch_pending_context_conversation(context_id)
        initial = await opened.contexts.snapshot(context_id)
        (execution_record,) = initial.runs
        run_id = execution_record.invocation.run_id
        executor = _ExhaustedExecutor()
        proxy = _LostExitReply(opened.contexts)
        completed = anyio.Event()

        @asynccontextmanager
        async def factory(
            *, activation: RunActivation, filesystem: ContextFilesystemProjection
        ) -> AsyncIterator[PythonRuntimeActor]:
            async with PythonRuntimeActor.running(
                executor=executor, mailbox_capacity=2, clock=lambda: OccurredAt(time())
            ) as actor:
                yield actor

        async def complete(run: RunRecord) -> None:
            assert run.invocation.run_id == run_id
            completed.set()

        async with build_native_execution_supervisor(
            proxy, tmp_path, factory, complete, owner=context_id
        ) as execution:
            await execution.start(context_id)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
            await opened.commands.submit(
                context_id,
                Command(
                    command_id=CommandId("cancel-during-provider-call"),
                    name=CANCEL_RUN,
                    data=CancelRun(
                        context_id=context_id,
                        run_id=run_id,
                        mode=CancellationMode.GRACEFUL,
                        message_id=MessageId("cancel-during-provider-call"),
                        occurred_at=OccurredAt(time()),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test:settlement"),
                        ),
                    ),
                ),
                deadline=actor_test_deadline(),
            )
            before = await opened.contexts.snapshot(context_id)
            assert before.run(run_id).phase is RunPhase.CANCELLING
            executor.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed.wait()
        state = await opened.contexts.snapshot(context_id)
        step = state.step(state.run(run_id).step_ids[0])
        assert len(proxy.calls) == 2
        assert proxy.calls[0] == proxy.calls[1]
        assert proxy.receipts[0] == proxy.receipts[1]
        assert state.run(run_id).phase is RunPhase.CANCELLED
        assert step.terminal is not None
        assert step.terminal.kind is StepTerminalKind.ERROR
        assert step.terminal.error is not None
        assert step.terminal.error.developer.summary == _SANITIZED_SUMMARY
        # Native exit records both Step and Run settlement in one canonical fact.
        assert proxy.receipts[0].message_ids == (step.terminal_message_id,)
        assert state.log_position == before.log_position + 1
        assert _RAW_UPSTREAM not in state.model_dump_json()


pytestmark = [
    pytest.mark.contract_family("runtime.provider"),
    pytest.mark.no_dashboard_release_input,
]
