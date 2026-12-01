"""Context Run shutdown closes its runtime and preserves the Context writer."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.context_execution import read_responsible
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import build_native_execution_supervisor
from helpers.python_values import python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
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
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.infra.runtime.context_execution import ContextExecutionSupervisor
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


@dataclass
class _SlowUnloadFactory:
    executor: _WaitingExecutor = field(default_factory=_WaitingExecutor)
    entered: anyio.Event = field(default_factory=anyio.Event)
    unloading: anyio.Event = field(default_factory=anyio.Event)
    exited: anyio.Event = field(default_factory=anyio.Event)

    def __call__(
        self,
        *,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> AbstractAsyncContextManager[PythonRuntimeActor]:
        return self._open(activation=activation, filesystem=filesystem)

    @asynccontextmanager
    async def _open(
        self,
        *,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> AsyncIterator[PythonRuntimeActor]:
        del activation, filesystem
        async with PythonRuntimeActor.running(
            executor=self.executor,
            mailbox_capacity=1,
            clock=lambda: OccurredAt(5.0),
        ) as actor:
            self.entered.set()
            yield actor
        self.unloading.set()
        with anyio.CancelScope(shield=True):
            await anyio.sleep(_RESIDENT_UNLOAD_DELAY_SECONDS)
        self.exited.set()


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


async def _wait_until_waiting(
    *,
    opened: NativeExternalRuns,
    subscription: ContextLogAdvanceSubscription,
    context_id: ContextId,
    run_id: RunId,
) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while (await opened.contexts.snapshot(context_id)).run(
            run_id
        ).phase is not RunPhase.WAITING:
            await subscription.receive()


async def test_external_cancellation_during_run_shutdown_unloads_runtime_and_keeps_context(
    tmp_path: Path,
) -> None:
    factory = _SlowUnloadFactory()
    async with native_external_runs(tmp_path) as opened:
        context_id = opened.instance.state.contexts.personal_context_id
        if context_id is None:
            raise ValueError("The actual Instance must have its personal Context")
        await opened.contexts.snapshot(context_id)
        subscription = opened.contexts.subscribe(context_id)
        run_id = await _admit_waiting_run(
            opened=opened,
            context_id=context_id,
        )
        supervisor: ContextExecutionSupervisor = build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            factory,
            _complete_run,
            owner=context_id,
        )
        supervisor_started = anyio.Event()
        shutdown_requested = anyio.Event()
        cancellation_during_unload = anyio.Event()

        async def run_supervisor() -> None:
            async with supervisor.running():
                await supervisor.start(context_id)
                supervisor_started.set()
                await shutdown_requested.wait()

        async def cancel_during_unload(scope: anyio.CancelScope) -> None:
            await factory.unloading.wait()
            with anyio.CancelScope(shield=True):
                await anyio.sleep(_EXTERNAL_CANCEL_SECONDS)
            cancellation_during_unload.set()
            scope.cancel()

        try:
            with anyio.CancelScope() as external_cancellation:
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(run_supervisor)
                    tasks.start_soon(cancel_during_unload, external_cancellation)
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await supervisor_started.wait()
                        await factory.entered.wait()
                        await factory.executor.completed.wait()
                        while (await opened.contexts.snapshot(context_id)).run(
                            run_id
                        ).phase is not RunPhase.WAITING:
                            await subscription.receive()
                    shutdown_requested.set()
                    await anyio.sleep_forever()
        finally:
            await subscription.aclose()

        assert cancellation_during_unload.is_set()
        assert factory.unloading.is_set()
        assert factory.exited.is_set()
        assert factory.executor.closed.is_set()

        state = await opened.contexts.snapshot(context_id)
        assert state.run(run_id).phase is RunPhase.WAITING
        assert state.record.lifecycle is ContextLifecycle.OPEN
        command_id = CommandId("metadata-after-run-shutdown")
        await opened.commands.submit(
            context_id,
            Command(
                command_id=command_id,
                name=CHANGE_CONTEXT_METADATA,
                data=ChangeContextMetadata(
                    context_id=context_id,
                    expected_revision=state.record.revision,
                    title="Still available after Run shutdown",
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
        assert (
            await opened.contexts.snapshot(context_id)
        ).record.title == "Still available after Run shutdown"


async def test_a_cancelled_stop_waiter_does_not_block_later_execution(
    tmp_path: Path,
) -> None:
    unloading = anyio.Event()
    release = anyio.Event()
    exited = anyio.Event()
    executions: list[_WaitingExecutor] = []

    @asynccontextmanager
    async def factory(
        *, activation: RunActivation, filesystem: ContextFilesystemProjection
    ) -> AsyncIterator[PythonRuntimeActor]:
        del activation, filesystem
        executor = _WaitingExecutor()
        executions.append(executor)
        async with PythonRuntimeActor.running(
            executor=executor, mailbox_capacity=1, clock=lambda: OccurredAt(5.0)
        ) as actor:
            yield actor
        if len(executions) == 1:
            unloading.set()
            with anyio.CancelScope(shield=True):
                await release.wait()
            exited.set()

    async with native_external_runs(tmp_path) as opened:
        owner = opened.instance.state.contexts.personal_context_id
        assert owner is not None
        first = await _admit_waiting_run(opened=opened, context_id=owner)
        subscription = opened.contexts.subscribe(owner)
        try:
            async with build_native_execution_supervisor(
                opened.contexts, tmp_path, factory, _complete_run, owner=owner
            ) as supervisor:
                await supervisor.start(owner)
                await _wait_until_waiting(
                    opened=opened,
                    subscription=subscription,
                    context_id=owner,
                    run_id=first,
                )
                cancelled = anyio.Event()
                scope = anyio.CancelScope()

                async def stop_once() -> None:
                    with scope:
                        await supervisor.stop(owner)
                    cancelled.set()

                async with anyio.create_task_group() as tasks:
                    try:
                        tasks.start_soon(stop_once)
                        await unloading.wait()
                        scope.cancel()
                        await cancelled.wait()
                        release.set()
                        await exited.wait()
                    finally:
                        release.set()
                        tasks.cancel_scope.cancel()
                settled_first = (await opened.contexts.snapshot(owner)).run(first)
                assert settled_first.phase is RunPhase.WAITING
                second = await _admit_waiting_run(
                    opened=opened, context_id=owner, identity="second"
                )
                await supervisor.start(owner)
                await _wait_until_waiting(
                    opened=opened,
                    subscription=subscription,
                    context_id=owner,
                    run_id=second,
                )
                state = await opened.contexts.snapshot(owner)
                assert state.run(first) == settled_first
                assert state.run(second).phase is RunPhase.WAITING
                assert len(executions) == 2
        finally:
            release.set()
            await subscription.aclose()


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
