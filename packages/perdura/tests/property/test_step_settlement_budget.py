"""Settlement budgets at the real native Context Actor submission boundary."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

import anyio
import pytest
from helpers.held_loop_clock import HeldLoopClock, held_loop_clock
from helpers.native_external_runs import native_external_runs
from helpers.native_run_execution import build_native_execution_supervisor
from helpers.python_values import python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from hypothesis import example, given, settings
from hypothesis import strategies as st
from perdura.abi.execution.run_phase import RunPhase
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    RunActivation,
    StepExecutionReport,
)
from perdura.kernel.execution.models import StepCompletedExit, StepExitKind, StepOutput
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.commands import RunReturn
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import CommandId, ContextId, OccurredAt


class _RecordingContexts:
    def __init__(self, contexts: ContextSupervisor) -> None:
        self.contexts = contexts
        self.observed_remaining_seconds: list[float] = []
        self.submitted: list[Command] = []

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return await self.contexts.snapshot(context_id)

    async def current(self, context_id: ContextId) -> ContextState:
        return await self.contexts.current(context_id)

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
            self.observed_remaining_seconds.append(
                deadline.remaining_seconds(anyio.current_time())
            )
            self.submitted.append(command)
        return await self.contexts.submit(context_id, command, deadline=deadline)


class _Executor:
    def __init__(self, consumed_share: float, clock: HeldLoopClock) -> None:
        self.consumed_share = consumed_share
        self.clock = clock
        self.calls = 0

    async def execute(
        self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
    ) -> StepExecutionReport:
        self.calls += 1
        self.clock.advance(self.consumed_share)
        value = python_value_ref(str(directive.step_id), "budget-return")
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED, output=StepOutput(value=value)
            ),
            transition=RunReturn(value=value),
        )

    async def close(self) -> None:
        return None


@settings(max_examples=25, deadline=None)
@example(consumed_share=0, settlement_timeout_seconds=0.5)
@given(
    consumed_share=st.floats(min_value=0.0, max_value=0.9),
    settlement_timeout_seconds=st.floats(min_value=0.5, max_value=30.0),
)
async def test_settlement_deadline_is_positive_whatever_execution_left_behind(
    consumed_share: float, settlement_timeout_seconds: float
) -> None:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        async with native_external_runs(root) as opened:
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
            (run,) = (await opened.contexts.snapshot(context_id)).runs
            run_id = run.invocation.run_id
            proxy = _RecordingContexts(opened.contexts)
            completed = anyio.Event()

            @asynccontextmanager
            async def factory(
                *, activation: RunActivation, filesystem: ContextFilesystemProjection
            ) -> AsyncIterator[PythonRuntimeActor]:
                async with PythonRuntimeActor.running(
                    executor=executor,
                    mailbox_capacity=2,
                    clock=lambda: OccurredAt(time()),
                ) as actor:
                    yield actor

            async def complete(run: RunRecord) -> None:
                assert run.invocation.run_id == run_id
                completed.set()

            with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                with held_loop_clock() as clock:
                    executor = _Executor(consumed_share, clock)
                    async with build_native_execution_supervisor(
                        proxy,
                        root,
                        factory,
                        complete,
                        owner=context_id,
                        execution_config=StepExecutionConfig(
                            runtime_operation_timeout_seconds=2,
                            step_settlement_timeout_seconds=settlement_timeout_seconds,
                        ),
                    ) as execution:
                        await execution.start(context_id)
                        await completed.wait()
                if not completed.is_set():
                    state = await opened.contexts.snapshot(context_id)
                    pytest.fail(state.run(run_id).model_dump_json())
            state = await opened.contexts.snapshot(context_id)
            assert state.run(run_id).phase is RunPhase.SUCCEEDED, (
                state.run(run_id).error.summary if state.run(run_id).error else None
            )
            assert state.step(state.run(run_id).step_ids[0]).terminal is not None
            command_ids = {command.command_id for command in proxy.submitted}
            assert len(command_ids) == 1
            (command_id,) = command_ids
            receipt = await opened.contexts.read_command_receipt(context_id, command_id)
            assert receipt is not None
            (step,) = state.steps_of(run_id)
            assert receipt.receipt.message_ids.count(step.terminal_message_id) == 1
            assert len(state.steps_of(run_id)) == 1
            assert (
                sum(step.terminal is not None for step in state.steps_of(run_id)) == 1
            )
            observed = proxy.observed_remaining_seconds[0]
            assert observed == pytest.approx(settlement_timeout_seconds)


@given(
    settlement_timeout_seconds=st.one_of(
        st.floats(max_value=0.0), st.just(float("inf")), st.just(float("nan"))
    )
)
def test_a_settlement_budget_that_cannot_fund_an_append_is_refused(
    settlement_timeout_seconds: float,
) -> None:
    with pytest.raises(ValueError, match="settlement_timeout_seconds"):
        StepExecutionConfig(
            runtime_operation_timeout_seconds=2,
            step_settlement_timeout_seconds=settlement_timeout_seconds,
        )
