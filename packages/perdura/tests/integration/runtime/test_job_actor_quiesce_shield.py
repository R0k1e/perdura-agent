"""Context Run shutdown closes its runtime and preserves the Context writer."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.context_execution import read_responsible
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import build_native_execution_supervisor
from helpers.python_values import python_value_ref
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import (
    RunWaitReason,
    RunWaitReasonKind,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import ADMIT_RUN
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    RunActivation,
    StepExecutionReport,
)
from perdura.kernel.execution.models import (
    StepCompletedExit,
    StepExitKind,
    StepOutput,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.run.commands import RunReturn, RunWait
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)

_RESIDENT_UNLOAD_DELAY_SECONDS = 1.0
_EXTERNAL_CANCEL_SECONDS = 0.2
pytestmark = [
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]


@dataclass
class _WaitingExecutor:
    completed: anyio.Event = field(default_factory=anyio.Event)
    closed: anyio.Event = field(default_factory=anyio.Event)

    async def execute(
        self,
        directive: ExecuteCommittedStep,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        del directive, execution_deadline
        output = StepOutput(value=None)
        self.completed.set()
        return StepExecutionReport(
            exit=StepCompletedExit(kind=StepExitKind.COMPLETED, output=output),
            transition=RunWait(
                message_ids=(),
                reason=RunWaitReason(kind=RunWaitReasonKind.REQUESTED),
            ),
        )

    async def close(self) -> None:
        self.closed.set()


async def _admit_waiting_run(
    *,
    opened: NativeExternalRuns,
    context_id: ContextId,
    identity: str = "shutdown-waiting",
) -> RunId:
    state = await opened.contexts.snapshot(context_id)
    lineage = ContextLineage(nodes=(state.record,))
    command_id = CommandId(f"admit-{identity}-run")
    run_id = RunId(f"{identity}-run")
    await opened.contexts.submit(
        context_id,
        Command(
            command_id=command_id,
            name=ADMIT_RUN,
            data=AdmitRun(
                invocation=RunInvocation(
                    context_id=context_id,
                    run_id=run_id,
                    operation_id=OperationId(f"{identity}-operation"),
                ),
                lineage=lineage,
                configuration=resolve_context(lineage),
                responsible=read_responsible(state),
                message_id=derive_message_id(command_id, 0),
                occurred_at=opened.instance.command_time(),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("test.run-shutdown"),
                ),
                system_recovery_ceiling=3,
            ),
        ),
        deadline=create_local_deadline(5),
    )
    return run_id


async def _complete_run(_run: RunRecord) -> None:
    return None


async def test_completed_run_housekeeping_cannot_redispatch_a_settled_step(
    tmp_path: Path,
) -> None:
    second_started = anyio.Event()
    release_second = anyio.Event()
    housekeeping = anyio.Event()
    release_housekeeping = anyio.Event()
    executions: list[RunId] = []
    first: RunId | None = None
    second: RunId | None = None

    class ReturningExecutor(_WaitingExecutor):
        async def execute(
            self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
        ) -> StepExecutionReport:
            run_id = directive.run.invocation.run_id
            executions.append(run_id)
            if run_id == second:
                second_started.set()
                await release_second.wait()
            value = python_value_ref(str(directive.step_id), "return-value")
            return StepExecutionReport(
                exit=StepCompletedExit(
                    kind=StepExitKind.COMPLETED, output=StepOutput(value=value)
                ),
                transition=RunReturn(value=value),
            )

    @asynccontextmanager
    async def factory(
        *, activation: RunActivation, filesystem: ContextFilesystemProjection
    ) -> AsyncIterator[PythonRuntimeActor]:
        del activation, filesystem
        async with PythonRuntimeActor.running(
            executor=ReturningExecutor(),
            mailbox_capacity=1,
            clock=lambda: OccurredAt(5),
        ) as actor:
            yield actor

    async with native_external_runs(tmp_path) as opened:
        owner = opened.instance.state.contexts.personal_context_id
        assert owner is not None
        subscription = opened.contexts.subscribe(owner)

        async def wait_terminal(run_id: RunId) -> None:
            while (await opened.contexts.snapshot(owner)).run(
                run_id
            ).phase is not RunPhase.SUCCEEDED:
                await subscription.receive()

        async def complete(run: RunRecord) -> None:
            if (
                run.invocation.run_id == first
                and second_started.is_set()
                and not housekeeping.is_set()
            ):
                housekeeping.set()
                await release_housekeeping.wait()

        try:
            async with build_native_execution_supervisor(
                opened.contexts, tmp_path, factory, complete, owner=owner
            ) as supervisor:
                first = await _admit_waiting_run(
                    opened=opened, context_id=owner, identity="first-return"
                )
                await supervisor.start(owner)
                await wait_terminal(first)
                second = await _admit_waiting_run(
                    opened=opened, context_id=owner, identity="second-return"
                )
                await second_started.wait()
                state = await opened.contexts.snapshot(owner)
                command_id = CommandId("wake-housekeeping")
                await opened.commands.submit(
                    owner,
                    Command(
                        command_id=command_id,
                        name=CHANGE_CONTEXT_METADATA,
                        data=ChangeContextMetadata(
                            context_id=owner,
                            expected_revision=state.record.revision,
                            title="Observe while a Step completes",
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=opened.instance.command_time(),
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=RuntimeComponentId("test.run-shutdown"),
                            ),
                        ),
                    ),
                    deadline=create_local_deadline(5),
                )
                await housekeeping.wait()
                release_second.set()
                await wait_terminal(second)
                third = await _admit_waiting_run(
                    opened=opened, context_id=owner, identity="third-return"
                )
                release_housekeeping.set()
                await supervisor.start(owner)
                # Commits finish on the message log's worker thread, which task
                # quiescence cannot see; wait for the committed terminal phase.
                await wait_terminal(third)
                state = await opened.contexts.snapshot(owner)
                assert state.run(third).phase is RunPhase.SUCCEEDED
                assert executions == [first, second, third]
        finally:
            release_second.set()
            release_housekeeping.set()
            await subscription.aclose()
