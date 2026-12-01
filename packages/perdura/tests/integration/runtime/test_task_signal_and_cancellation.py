"""Context cancellation crosses the public API, canonical log, and runtime owner.

The former Job/Task cancellation harness is retired with the fresh Context
format. Kernel mode decisions and escalation remain covered by the Run-native
selectors in ``unit/kernel/context/test_run_execution.py`` and
``unit/infra/runtime/test_context_execution.py``. This module keeps the
observable cancellation behavior that needs a native Context and runtime.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_active_run import create_native_context, start_native_run
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import build_native_execution_supervisor
from helpers.python_values import python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.runtime_context import runtime_context
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.control import CONTEXT_CONTROLLED, ContextControlled
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.lifecycle_commands import (
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.committed_step_executor import (
    CommittedStepExecution,
    CommittedStepExecutor,
)
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    RunActivation,
    StepExecutionReport,
)
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationModeOrigin,
    StepCompletedExit,
    StepExecutionRecord,
    StepExitKind,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationAvailability,
    NamespaceGenerationFailure,
    NamespaceGenerationPayload,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_generation,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.execution.step_namespace_generations import (
    PublishedStepNamespaceGenerations,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunReturn,
    RunWait,
)
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.kernel.run.messages import RUN_CANCEL_REQUESTED, RunChanged
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]

_NAMESPACE_VALUE_GRAPH = b"run-cancel-namespace"


@dataclass
class _Clock:
    now: OccurredAt

    def __call__(self) -> OccurredAt:
        return self.now


@dataclass
class _CompletedRun:
    runs: list[RunRecord] = field(default_factory=list)
    observed: anyio.Event = field(default_factory=anyio.Event)

    async def __call__(self, run: RunRecord) -> None:
        self.runs.append(run)
        self.observed.set()


@dataclass
class _GenerationFailures:
    failures: list[NamespaceGenerationFailure] = field(default_factory=list)

    def publish(self, failure: NamespaceGenerationFailure) -> None:
        self.failures.append(failure)


@dataclass
class _CompletedStepRuntime:
    """Hold one real committed Step open, then return a publishable namespace."""

    started: anyio.Event = field(default_factory=anyio.Event)
    release: anyio.Event = field(default_factory=anyio.Event)
    closed: anyio.Event = field(default_factory=anyio.Event)
    restores: list[bytes] = field(default_factory=list)
    dumps: int = 0
    calls: int = 0

    async def run(
        self,
        directive: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        del execution_deadline
        self.calls += 1
        self.started.set()
        await self.release.wait()
        output = StepOutput(value=python_value_ref("cancelled-step-output"))
        return StepExecutionReport(
            exit=StepCompletedExit(kind=StepExitKind.COMPLETED, output=output),
            transition=RunContinue(),
            execution=StepExecutionRecord(
                execution_ms=0.0,
                canonical_code="answer = 1",
                runtime_context=runtime_context(
                    context_id=directive.run.invocation.context_id,
                    run_id=directive.run.invocation.run_id,
                    step_id=directive.step_id,
                    step_index=int(directive.step_index),
                ),
                execution_result=output,
                text_output=StepTextOutput(display="", total_characters=0),
            ),
        )

    def shown_namespace(self) -> AgentDataPlaneNamespaceObservation | None:
        return None

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        del held_buffers
        self.dumps += 1
        return encode_generation(
            NamespaceGenerationPayload(
                availability=NamespaceGenerationAvailability.AVAILABLE,
                value_graph=_NAMESPACE_VALUE_GRAPH,
                handle_bindings=(),
                observation=AgentDataPlaneNamespaceObservation(
                    functions=(),
                    handles=(),
                    variables=(),
                    variable_memory_total_bytes=0,
                ),
            )
        )

    async def restore_namespace(
        self,
        payload: bytes,
        source_step_terminal_message_id: MessageId,
        *,
        expected_step_terminal_message_id: MessageId,
        environment_replaced: bool,
    ) -> None:
        del expected_step_terminal_message_id, environment_replaced
        del source_step_terminal_message_id
        self.restores.append(payload)

    def start_without_namespace(
        self,
        *,
        expected_step_terminal_message_id: MessageId | None,
        environment_replaced: bool,
    ) -> None:
        # The first Step of this attempt has no saved generation.
        del expected_step_terminal_message_id, environment_replaced

    async def close(self) -> None:
        self.closed.set()


@dataclass
class _WaitingExecutor:
    """Finish one Step with a durable wait that settles its execution."""

    completed: anyio.Event = field(default_factory=anyio.Event)
    closed: anyio.Event = field(default_factory=anyio.Event)
    calls: int = 0

    async def execute(
        self,
        directive: ExecuteCommittedStep,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        del directive, execution_deadline
        self.calls += 1
        output = StepOutput(value=python_value_ref("waiting-step-output"))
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


class _GenerationActorFactory:
    def __init__(
        self,
        runtime: _CompletedStepRuntime,
        store: FilesystemNamespaceGenerationStore,
        failures: _GenerationFailures,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self.runtime = runtime
        self.store = store
        self.failures = failures
        self.clock = clock

    def __call__(
        self,
        *,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> AbstractAsyncContextManager[PythonRuntimeActor]:
        del filesystem
        return self._open(activation)

    @asynccontextmanager
    async def _open(
        self, activation: RunActivation
    ) -> AsyncIterator[PythonRuntimeActor]:
        run = activation.run
        executor = CommittedStepExecutor(
            context_id=run.invocation.context_id,
            run_id=run.invocation.run_id,
            attempt=activation.attempt,
            runtime=self.runtime,
            generations=PublishedStepNamespaceGenerations(
                context_id=run.invocation.context_id,
                run_id=run.invocation.run_id,
                generation_store=self.store,
                generation_observer=self.failures,
            ),
        )
        async with PythonRuntimeActor.running(
            executor=executor,
            mailbox_capacity=2,
            clock=self.clock,
        ) as actor:
            yield actor


class _WaitingActorFactory:
    def __init__(
        self, executor: _WaitingExecutor, clock: Callable[[], OccurredAt]
    ) -> None:
        self.executor = executor
        self.clock = clock

    def __call__(
        self,
        *,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> AbstractAsyncContextManager[PythonRuntimeActor]:
        del activation, filesystem
        return self._open()

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[PythonRuntimeActor]:
        async with PythonRuntimeActor.running(
            executor=self.executor,
            mailbox_capacity=2,
            clock=self.clock,
        ) as actor:
            yield actor


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:run-cancellation"),
    )


async def _create_context_with_pending_execution(
    opened: NativeExternalRuns, key: str
) -> tuple[ContextId, RunId]:
    context_id = await create_native_context(opened, key=key)
    await opened.conversation.dispatch_pending_context_conversation(context_id)
    state = await opened.contexts.snapshot(context_id)
    (run,) = state.runs
    return context_id, run.invocation.run_id


async def _cancel_context(
    opened: NativeExternalRuns, context_id: ContextId, *, key: str
) -> None:
    state = await opened.contexts.snapshot(context_id)
    response = await opened.client.post(
        f"/api/v1/contexts/{context_id}:cancel",
        headers={"Idempotency-Key": key},
        json={"expected_revision": state.record.control_revision},
    )
    assert response.status_code == 200, response.text


async def _wait_for_phase(
    opened: NativeExternalRuns,
    context_id: ContextId,
    run_id: RunId,
    phase: RunPhase,
) -> ContextState:
    subscription = opened.contexts.subscribe(context_id)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                state = await opened.contexts.snapshot(context_id)
                if state.run(run_id).phase is phase:
                    return state
                await subscription.receive()
    finally:
        await subscription.aclose()


async def _close_context(
    opened: NativeExternalRuns,
    context_id: ContextId,
    *,
    occurred_at: OccurredAt,
) -> None:
    state = await opened.contexts.snapshot(context_id)
    await opened.commands.submit(
        context_id,
        Command(
            command_id=CommandId("close-after-run-cancel"),
            name=REQUEST_CONTEXT_CLOSE,
            data=RequestContextClose(
                context_id=context_id,
                expected_revision=state.record.revision,
                message_id=MessageId("close-after-run-cancel"),
                occurred_at=occurred_at,
                source=_source(),
            ),
        ),
        deadline=actor_test_deadline(),
    )


async def test_public_graceful_cancel_settles_the_step_and_keeps_its_generation(
    tmp_path: Path,
) -> None:
    """A graceful Run cancellation waits for its committed Step boundary."""

    async with native_external_runs(tmp_path) as opened:
        context_id, run_id = await _create_context_with_pending_execution(
            opened, "graceful-run-cancel"
        )
        clock = _Clock(opened.instance.command_time())
        runtime = _CompletedStepRuntime()
        store = FilesystemNamespaceGenerationStore(tmp_path / "generations")
        failures = _GenerationFailures()
        factory = _GenerationActorFactory(runtime, store, failures, clock)
        completed = _CompletedRun()
        execution_config = StepExecutionConfig(runtime_operation_timeout_seconds=10)
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            factory,
            completed,
            owner=context_id,
            clock=clock,
            execution_config=execution_config,
        ) as execution:
            await execution.start(context_id)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await runtime.started.wait()

            await _cancel_context(opened, context_id, key="graceful-active-run-cancel")
            cancelling = (
                await _wait_for_phase(opened, context_id, run_id, RunPhase.CANCELLING)
            ).run(run_id)
            assert cancelling.phase is RunPhase.CANCELLING

            runtime.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed.observed.wait()

            clock.now = OccurredAt(
                float(cancelling.transitioned_at)
                + execution_config.cancellation_escalation_seconds
                + 1
            )
            await _close_context(opened, context_id, occurred_at=clock.now)
            await anyio.wait_all_tasks_blocked()

        state = await opened.contexts.snapshot(context_id)
        run = state.run(run_id)
        cancellation_events = await opened.contexts.read_by_name(
            context_id,
            RUN_CANCEL_REQUESTED,
            after=LogPosition(0),
            limit=10,
        )
        run_cancellations = [
            item
            for item in cancellation_events
            if isinstance(item[2].data, RunChanged)
            and item[2].data.run.invocation.run_id == run_id
        ]
        assert len(run_cancellations) == 1, [
            (
                item[2].meta.id,
                item[2].data.run.phase,
                item[2].data.run.cancellation_mode,
                item[2].data.run.cancellation_mode_origin,
                item[2].meta.at,
            )
            for item in run_cancellations
            if isinstance(item[2].data, RunChanged)
        ]
        cancellation = run_cancellations[0][2]
        assert isinstance(cancellation.data, RunChanged)
        assert cancellation.data.run.cancellation_mode is CancellationMode.GRACEFUL
        assert cancellation.data.run.cancellation_mode_origin is (
            CancellationModeOrigin.REQUESTED
        )
        assert run.phase is RunPhase.CANCELLED
        assert run.error is None
        assert state.record.goal_outcome is None
        assert runtime.closed.is_set()
        assert runtime.dumps == 1
        assert len(run.step_ids) == 1
        assert runtime.restores == []
        assert failures.failures == []

        step = state.step(run.step_ids[0])
        assert step.terminal is not None
        assert step.terminal.kind is StepTerminalKind.COMPLETED
        assert step.terminal.namespace_manifest_sha256 is not None
        assert state.namespace_head is not None
        published = state.namespace_head.generation
        assert published.step_terminal_message_id == step.terminal_message_id
        stored = store.read(context_id, run_id, (published,))
        assert stored is not None
        assert stored.reference == published
        payload = NamespaceGenerationPayload.model_validate(
            decode_generation(stored.payload)
        )
        assert payload.value_graph == _NAMESPACE_VALUE_GRAPH


async def test_public_cancel_preserves_a_waiting_execution_without_fabricating_failure(
    tmp_path: Path,
) -> None:
    """Context cancellation preserves an already settled wait and its Step."""

    async with native_external_runs(tmp_path) as opened:
        context_id, run_id = await _create_context_with_pending_execution(
            opened, "cancel-waiting-context"
        )
        clock = _Clock(opened.instance.command_time())
        executor = _WaitingExecutor()
        factory = _WaitingActorFactory(executor, clock)
        completed = _CompletedRun()
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            factory,
            completed,
            owner=context_id,
            clock=clock,
            execution_config=StepExecutionConfig(runtime_operation_timeout_seconds=10),
        ) as execution:
            await execution.start(context_id)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed.observed.wait()
            waiting = await _wait_for_phase(
                opened, context_id, run_id, RunPhase.WAITING
            )
            await _cancel_context(opened, context_id, key="cancel-settled-wait")
            cancelled = await opened.contexts.snapshot(context_id)
            assert cancelled.runs == waiting.runs
            assert cancelled.steps == waiting.steps
            assert cancelled.record.control_action is ContextControlAction.CANCEL
            assert cancelled.record.control_execution_id is None
            assert (
                cancelled.record.control_revision == waiting.record.control_revision + 1
            )

        state = await opened.contexts.snapshot(context_id)
        run = state.run(run_id)
        step = state.step(run.step_ids[0])
        assert run.phase is RunPhase.WAITING
        assert run.error is None
        assert executor.closed.is_set()
        assert step.terminal is not None
        assert step.terminal.kind is StepTerminalKind.COMPLETED
        assert step.terminal.error is None


async def test_public_graceful_cancel_records_one_run_cancellation_fact(
    tmp_path: Path,
) -> None:
    """The owner-visible cancellation fact uses the canonical Run message."""

    async with native_external_runs(tmp_path) as opened:
        context_id, run_id = await _create_context_with_pending_execution(
            opened, "queued-run-cancel-intent"
        )
        initial = await opened.contexts.snapshot(context_id)
        body = {"expected_revision": initial.record.control_revision}
        response = await opened.client.post(
            f"/api/v1/contexts/{context_id}:cancel",
            headers={"Idempotency-Key": "queued-context-cancel-intent"},
            json=body,
        )
        assert response.status_code == 200, response.text
        committed = await opened.contexts.snapshot(context_id)
        replay = await opened.client.post(
            f"/api/v1/contexts/{context_id}:cancel",
            headers={"Idempotency-Key": "queued-context-cancel-intent"},
            json=body,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == response.json()
        assert await opened.contexts.snapshot(context_id) == committed
        controls = await opened.contexts.read_by_name(
            context_id, CONTEXT_CONTROLLED, after=LogPosition(0), limit=10
        )
        assert len(controls) == 1
        assert isinstance(controls[0][2].data, ContextControlled)
        assert controls[0][2].data.action is ContextControlAction.CANCEL
        assert controls[0][2].data.execution_id == run_id
        completed = _CompletedRun()
        executor = _WaitingExecutor()
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            _WaitingActorFactory(executor, _Clock(opened.instance.command_time())),
            completed,
            owner=context_id,
        ) as execution:
            await execution.start(context_id)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed.observed.wait()
        assert executor.calls == 0
        events = await opened.contexts.read_by_name(
            context_id,
            RUN_CANCEL_REQUESTED,
            after=LogPosition(0),
            limit=10,
        )
        assert len(events) == 1
        message = events[0][2]
        assert isinstance(message.data, RunChanged)
        assert message.data.run.invocation.run_id == run_id
        assert message.data.run.phase is RunPhase.CANCELLED
        assert message.data.run.cancellation_mode is CancellationMode.GRACEFUL


async def test_public_cancel_does_not_change_a_succeeded_run(tmp_path: Path) -> None:
    """A Context control preserves the goal outcome and settled execution."""

    async with native_external_runs(tmp_path) as opened:
        context_id, run_id = await _create_context_with_pending_execution(
            opened, "succeeded-before-cancel"
        )
        step_id = await start_native_run(opened, context_id, run_id)
        before = await opened.contexts.snapshot(context_id)
        step = before.step(step_id)
        output = StepOutput(value=python_value_ref("successful-run-result"))
        await opened.commands.submit(
            context_id,
            Command(
                command_id=CommandId("settle-before-terminal-cancel"),
                name=RECORD_STEP_EXIT,
                data=RecordStepExit(
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                    attempt=step.attempt,
                    terminal=StepTerminal(
                        kind=StepTerminalKind.COMPLETED,
                        output=output,
                        error=None,
                    ),
                    execution=StepExecutionRecord(
                        execution_ms=0.0,
                        canonical_code="return 'done'",
                        runtime_context=runtime_context(
                            context_id=context_id,
                            run_id=run_id,
                            step_id=step_id,
                            step_index=int(step.seq),
                        ),
                        execution_result=output,
                        text_output=StepTextOutput(display="", total_characters=0),
                    ),
                    transition=RunReturn(value=output.value),
                    message_id=MessageId("step-returned-before-cancel"),
                    occurred_at=OccurredAt(float(step.started_at) + 5),
                    source=_source(),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        succeeded = await opened.contexts.snapshot(context_id)
        assert succeeded.run(run_id).phase is RunPhase.SUCCEEDED

        await _cancel_context(opened, context_id, key="cancel-after-goal-return")
        cancelled = await opened.contexts.snapshot(context_id)
        assert cancelled.runs == succeeded.runs
        assert cancelled.steps == succeeded.steps
        assert cancelled.record.goal_outcome == succeeded.record.goal_outcome
        assert cancelled.record.control_action is ContextControlAction.CANCEL
        assert cancelled.record.control_execution_id is None
        assert (
            cancelled.record.control_revision == succeeded.record.control_revision + 1
        )
        events = await opened.contexts.read_by_name(
            context_id,
            RUN_CANCEL_REQUESTED,
            after=LogPosition(0),
            limit=10,
        )
        assert len(events) == 0
