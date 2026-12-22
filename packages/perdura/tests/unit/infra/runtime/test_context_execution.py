"""Native execution uses real Context Actor transactions and Python Actor residency."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import responsible_descriptor
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import (
    NATIVE_EXECUTION_CONFIG,
    CallbackCodeRuns,
    NativeExecutionConfigurationChecks,
    NativeExecutionProjection,
    build_native_execution_supervisor,
)
from helpers.python_values import encoded_python_value, python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.context_operations import (
    ContextDelegateRequest,
    ContextHostOperation,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_transform import (
    MessagePresentationRegistration,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_submission import record_inference_end, submit_model_code
from perdura.app.context_actor_access import (
    ContextLogAdvanceSubscription,
)
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.context_export_reads import ContextExportReads
from perdura.app.context_reference_delivery import ContextReferenceDelivery
from perdura.app.context_step_admission import ContextStepAdmission
from perdura.contracts.public.context_creation import ContextCreated
from perdura.infra.persistence.context.layout import context_filesystem_roots
from perdura.infra.runtime.context_execution import ContextRunLoop
from perdura.infra.runtime.context_observer_supervisor import (
    ObserverRestartPolicy,
)
from perdura.infra.runtime.context_reference_inputs import ContextReferenceInputs
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.runtime.execution.step_runtime_preparation import (
    BoundStepRuntimePreparationResolver,
)
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
    demoted_namespace_generation_dir,
    namespace_generation_dir,
)
from perdura.infra.runtime.sandbox.zmq_hub import ZMQPeerUnreachable
from perdura.infra.telemetry.runtime_diagnostics import (
    BindableRuntimeDiagnosticSink,
)
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    SETTLE_CODE_RUN,
    SUBMIT_CODE_RUN,
    ClaimCodeRun,
    RecordCodeRunTransition,
    SettleCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_GOAL_CHANGED,
    CODE_RUN_SETTLED,
    CodeDecisionRequest,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    ContextInferenceOrigin,
)
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.definitions import (
    ADMIT_RUN,
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.execution_input import pending_context_event_origins
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
    build_context_filesystem_projection,
)
from perdura.kernel.context.lifecycle_commands import (
    REQUEST_CONTEXT_CLOSE,
    RequestContextClose,
)
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
)
from perdura.kernel.context.received_message import ContextMessageReceived
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.routing import DeliveryBasis
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK, START_WORK
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    WorkItemOrigin,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase, WorkReturn
from perdura.kernel.execution.agent_projection import build_dashboard_work_items
from perdura.kernel.execution.agent_prompt_segments import RetainedDefinitionSegment
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    RunActivation,
    StepExecutionReport,
)
from perdura.kernel.execution.execution_identity import (
    derive_step_exit_command_id,
    derive_step_terminal_message_id,
)
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationModeOrigin,
    ErrorCategory,
    StepCompletedExit,
    StepError,
    StepExecutionRecord,
    StepExitKind,
    StepFailedExit,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    NamespaceGenerationManifest,
    NamespaceGenerationPayload,
    NamespaceGenerationRef,
    NamespacePayloadChecksum,
    dump_namespace,
    load_namespace,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.namespace_transport import decode_generation
from perdura.kernel.execution.opening_brief import (
    opening_brief_message_ids,
)
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.execution.runtime_context import RecordedStepRuntimeContext
from perdura.kernel.execution.sandbox_errors import (
    SANDBOX_DEATH_STEP_ERROR_LOCATION,
    SANDBOX_DEATH_STEP_ERROR_SUMMARY,
    SandboxCrashError,
)
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    acknowledge_context_ready,
    admit_context_intent,
)
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    CurrentMessageDefinitionArtifacts,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.run.commands import (
    CancelRun,
    RecordStepExit,
    RunContinue,
    RunFail,
    RunReturn,
    RunWait,
    StartRun,
    StartStep,
)
from perdura.kernel.run.definitions import (
    CANCEL_RUN,
    RECORD_STEP_EXIT,
    START_RUN,
    START_STEP,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.messages import STEP_EXIT_RECORDED
from perdura.kernel.run.models import MUTATING_RUN_PHASES, RunInvocation, RunRecord
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import BaseModel


@dataclass(frozen=True)
class _RunPublication:
    message: Message
    definitions: tuple[MessageDefinition, ...] = ()
    presentations: tuple[MessagePresentationRegistration, ...] = ()


class Publications:
    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        if not isinstance(state, ContextState) or state.definition_pins:
            raise ValueError("This composition admits Runs with no package pins")
        return _RunPublication(message=message)

    async def load_current(self, state: BaseModel) -> CurrentMessageDefinitionArtifacts:
        return CurrentMessageDefinitionArtifacts(definitions=(), presentations=())


class Artifacts:
    async def build(self) -> ContextActorArtifacts:
        registry = MessageDefinitionRegistry()
        for definition in context_message_definitions():
            registry.register(definition)
        registry.close()
        definitions, installer = compose_effective_message_definition_registry(registry)
        commands = CommandDefinitionRegistry()
        for definition in context_command_definitions(
            # Steps these cases record are identical filler; the no-progress
            # limit is not what they are about.
            StepExecutionConfig(
                runtime_operation_timeout_seconds=5, max_steps_without_progress=1_000
            ),
            message_definitions=definitions,
            skill_is_effective=no_effective_skills,
            delivery_policies=fixture_delivery_policy,
        ):
            commands.register(definition)
        commands.close()
        return ContextActorArtifacts(
            guides=MessageGuideContributionRegistry(),
            commands=commands,
            message_definitions=definitions,
            publication_loader=Publications(),
            publication_installer=installer,
        )


_OWNER = ContextId("personal")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


@asynccontextmanager
async def _context(tmp_path: Path) -> AsyncIterator[ContextSupervisor]:
    directory = admit_context_intent(
        ContextDirectory(),
        ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(_OWNER),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None,
            context_id=_OWNER,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create"),
            title="Personal",
            instructions="Work",
        ),
        MessageId("provisioned"),
    )
    contexts = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        activity=LogAdvanceHub(location="Execution test activity"),
        instance_root=tmp_path,
        directory=lambda: directory,
        artifacts=Artifacts(),
        clock=lambda: OccurredAt(time()),
        mailbox_capacity=8,
        command_timeout_seconds=2,
        shutdown_timeout_seconds=2,
    )
    async with contexts.running():
        opened = await contexts.ensure_context(directory.entries[0])
        directory = acknowledge_context_ready(
            directory, _OWNER, MessageId("provisioned"), opened
        )
        yield contexts


class _Executor:
    def __init__(
        self,
        *,
        block: bool = False,
        wait: bool = False,
        continue_first: bool = False,
        wait_first: bool = False,
    ) -> None:
        self.wait = wait
        self.wait_first = wait_first
        self.continue_first = continue_first
        self.directives: list[ExecuteCommittedStep] = []
        self.started = anyio.Event()
        self.release = anyio.Event()
        self.closed = anyio.Event()
        self.close_calls = 0
        if not block:
            self.release.set()

    async def execute(
        self, directive: ExecuteCommittedStep, *, execution_deadline: LocalDeadline
    ) -> StepExecutionReport:
        self.directives.append(directive)
        self.started.set()
        await self.release.wait()
        if self.continue_first and len(self.directives) == 1:
            return StepExecutionReport(
                exit=StepCompletedExit(
                    kind=StepExitKind.COMPLETED, output=StepOutput(value=None)
                ),
                transition=RunContinue(),
            )
        if self.wait or (self.wait_first and len(self.directives) == 1):
            return StepExecutionReport(
                exit=StepCompletedExit(
                    kind=StepExitKind.COMPLETED, output=StepOutput(value=None)
                ),
                transition=RunWait(message_ids=()),
            )
        value = python_value_ref(str(directive.step_id), "return")
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED, output=StepOutput(value=value)
            ),
            transition=RunReturn(value=value),
        )

    async def close(self) -> None:
        self.close_calls += 1
        self.closed.set()


class _ActorFactory:
    def __init__(self, executor: _Executor, *, fail_build: bool = False) -> None:
        self.executor = executor
        self.fail_build = fail_build
        self.activations: list[RunActivation] = []
        self.filesystems: list[ContextFilesystemProjection] = []
        self.closed_before_build: list[bool] = []

    @asynccontextmanager
    async def __call__(
        self, *, activation: RunActivation, filesystem: ContextFilesystemProjection
    ) -> AsyncIterator[PythonRuntimeActor]:
        self.activations.append(activation)
        self.filesystems.append(filesystem)
        self.closed_before_build.append(self.executor.closed.is_set())
        if self.fail_build:
            raise RuntimeError("Runtime construction failed")
        async with PythonRuntimeActor.running(
            executor=self.executor, mailbox_capacity=4, clock=lambda: OccurredAt(time())
        ) as actor:
            yield actor


class _Completions:
    def __init__(self, executor: _Executor) -> None:
        self.runs: list[RunRecord] = []
        self.observed = anyio.Event()
        self.executor = executor
        self.closed_at_completion: list[bool] = []

    async def __call__(self, run: RunRecord) -> None:
        self.runs.append(run)
        self.closed_at_completion.append(self.executor.closed.is_set())
        self.observed.set()


def _now() -> OccurredAt:
    return OccurredAt(time())


async def _admit(
    contexts: ContextSupervisor,
    identity: str = "run",
    *,
    recovery_of: RunId | None = None,
) -> None:
    state = await contexts.snapshot(_OWNER)
    await contexts.submit(
        _OWNER,
        Command(
            command_id=CommandId(f"admit-{identity}"),
            name=ADMIT_RUN,
            data=AdmitRun(
                invocation=RunInvocation(
                    context_id=_OWNER,
                    run_id=RunId(identity),
                    operation_id=OperationId(identity),
                    recovery_of=recovery_of,
                ),
                lineage=ContextLineage(nodes=(state.record,)),
                configuration=resolve_context(ContextLineage(nodes=(state.record,))),
                responsible=responsible_descriptor(_OWNER),
                message_id=MessageId(f"admitted-{identity}"),
                occurred_at=OccurredAt(time()),
                source=_SOURCE,
                system_recovery_ceiling=3,
            ),
        ),
        deadline=create_local_deadline(2),
    )


async def _cancel(contexts: ContextSupervisor, mode: CancellationMode) -> None:
    await contexts.submit(
        _OWNER,
        Command(
            command_id=CommandId(f"cancel-{mode}"),
            name=CANCEL_RUN,
            data=CancelRun(
                context_id=_OWNER,
                run_id=RunId("run"),
                mode=mode,
                message_id=MessageId(f"cancelled-{mode}"),
                occurred_at=OccurredAt(time()),
                source=_SOURCE,
            ),
        ),
        deadline=create_local_deadline(2),
    )


async def _request_close(contexts: ContextSupervisor) -> None:
    state = await contexts.snapshot(_OWNER)
    await contexts.submit(
        _OWNER,
        Command(
            command_id=CommandId("close-context"),
            name=REQUEST_CONTEXT_CLOSE,
            data=RequestContextClose(
                context_id=_OWNER,
                expected_revision=state.record.revision,
                message_id=MessageId("context-closing"),
                occurred_at=_now(),
                source=_SOURCE,
            ),
        ),
        deadline=create_local_deadline(2),
    )


@pytest.mark.anyio
async def test_closing_context_does_not_execute_or_fail_its_queued_run(tmp_path):
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        await _request_close(contexts)
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            await anyio.wait_all_tasks_blocked()
            pending = await contexts.snapshot(_OWNER)
            assert pending.run(RunId("run")).phase is RunPhase.QUEUED
            assert pending.record.lifecycle is ContextLifecycle.CLOSING
            await _cancel(contexts, CancellationMode.HARD)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        assert factory.activations == []
        assert completions.runs[0].phase is RunPhase.CANCELLED


@pytest.mark.anyio
@pytest.mark.parametrize("closing", (True, False), ids=("closing", "open"))
async def test_owner_exit_after_cancelled_stop_wakes_only_closing_context(
    tmp_path: Path, closing: bool
) -> None:
    exit_started = anyio.Event()
    allow_exit = anyio.Event()
    owner_exited = anyio.Event()

    class DelayedExitFactory(_ActorFactory):
        @asynccontextmanager
        async def __call__(
            self, *, activation: RunActivation, filesystem: ContextFilesystemProjection
        ) -> AsyncIterator[PythonRuntimeActor]:
            try:
                async with super().__call__(
                    activation=activation, filesystem=filesystem
                ) as actor:
                    yield actor
            finally:
                with anyio.CancelScope(shield=True):
                    exit_started.set()
                    await allow_exit.wait()
                    owner_exited.set()

    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(block=True, continue_first=True)
        factory = DelayedExitFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            try:
                await execution.start(_OWNER)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await executor.started.wait()
                if closing:
                    await _request_close(contexts)
                await _cancel(contexts, CancellationMode.GRACEFUL)
                executor.release.set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await exit_started.wait()
                assert executor.closed.is_set()

                stop_scope = anyio.CancelScope()
                stopping = anyio.Event()
                stopped_waiting = anyio.Event()
                received = anyio.Event()
                receiving = anyio.Event()
                in_receive = False
                subscription = contexts.subscribe_activity()

                async def stop_once() -> None:
                    with stop_scope:
                        stopping.set()
                        await execution.stop(_OWNER)
                    stopped_waiting.set()

                async def observe_activity() -> None:
                    nonlocal in_receive
                    in_receive = True
                    receiving.set()
                    try:
                        await subscription.receive()
                        received.set()
                    finally:
                        in_receive = False

                try:
                    async with anyio.create_task_group() as tasks:
                        try:
                            tasks.start_soon(stop_once)
                            await stopping.wait()
                            await anyio.wait_all_tasks_blocked()
                            assert not stopped_waiting.is_set()
                            stop_scope.cancel()
                            await stopped_waiting.wait()
                            assert not owner_exited.is_set()
                            tasks.start_soon(observe_activity)
                            await receiving.wait()
                            await anyio.wait_all_tasks_blocked()
                            assert in_receive
                            assert not received.is_set()
                            allow_exit.set()
                            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                                await owner_exited.wait()
                                await completions.observed.wait()
                            if closing:
                                with anyio.fail_after(
                                    RUNTIME_OBSERVATION_BUDGET_SECONDS
                                ):
                                    await received.wait()
                            else:
                                await anyio.wait_all_tasks_blocked()
                                assert in_receive
                                assert not received.is_set()
                        finally:
                            allow_exit.set()
                            tasks.cancel_scope.cancel()
                finally:
                    await subscription.aclose()
                state = await contexts.snapshot(_OWNER)
                assert state.record.lifecycle is (
                    ContextLifecycle.CLOSING if closing else ContextLifecycle.OPEN
                )
                assert state.run(RunId("run")).phase is RunPhase.CANCELLED
                assert executor.close_calls == 1
            finally:
                allow_exit.set()


@pytest.mark.anyio
async def test_closing_context_allows_active_cancellation_and_cleanup(tmp_path):
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(block=True, continue_first=True)
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
            await _request_close(contexts)
            await _cancel(contexts, CancellationMode.GRACEFUL)
            executor.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        state = await contexts.snapshot(_OWNER)
        assert state.record.lifecycle is ContextLifecycle.CLOSING
        assert state.run(RunId("run")).phase is RunPhase.CANCELLED
        assert all(completions.closed_at_completion)


@pytest.mark.anyio
async def test_close_between_step_commit_and_dispatch_leaves_cancellation_to_its_command(
    tmp_path,
):
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        close_committed = anyio.Event()

        class CloseAtDispatch(NativeExecutionConfigurationChecks):
            async def require_context_access(self, context_id):
                state = await self.contexts.snapshot(context_id)
                if (
                    state.record.lifecycle is ContextLifecycle.OPEN
                    and state.active_step(RunId("run")) is not None
                ):
                    await _request_close(contexts)
                    close_committed.set()
                await super().require_context_access(context_id)

        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            completions,
            owner=_OWNER,
            configurations=CloseAtDispatch(contexts, _OWNER),
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await close_committed.wait()
            pending = await contexts.snapshot(_OWNER)
            assert pending.record.lifecycle is ContextLifecycle.CLOSING
            assert pending.run(RunId("run")).phase is RunPhase.RUNNING
            assert pending.active_step(RunId("run")) is not None
            await _cancel(contexts, CancellationMode.HARD)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        assert factory.activations == []
        assert completions.runs[0].phase is RunPhase.CANCELLED


@pytest.mark.anyio
async def test_stop_releases_a_blocked_admission_without_the_step_escalation(
    tmp_path: Path,
) -> None:
    """Admission is not a Step, so its stop cannot spend the Step's escalation.

    The shipped escalation is hundreds of seconds and this runner's per-test
    limit is 600s. A Host restart that opens two Hosts while admission is
    blocked would otherwise outlive that limit and kill the worker.
    """

    entered = anyio.Event()

    class BlockedAdmission(NativeExecutionConfigurationChecks):
        async def require_context_access(self, context_id: ContextId) -> None:
            entered.set()
            await anyio.sleep_forever()

    # Longer than the observation backstop below, so a stop that waits for the
    # escalation instead of cancelling the admission cannot pass.
    escalation = StepExecutionConfig(
        runtime_operation_timeout_seconds=30,
        decision_phase_timeout_seconds=30,
        compute_stop_grace_seconds=5,
        step_settlement_timeout_seconds=5,
        cancellation_escalation_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS * 2,
    )
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            completions,
            owner=_OWNER,
            configurations=BlockedAdmission(contexts, _OWNER),
            execution_config=escalation,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await execution.stop(_OWNER)
        state = await contexts.snapshot(_OWNER)
        assert state.record.lifecycle is ContextLifecycle.OPEN
        assert state.run(RunId("run")).phase is RunPhase.QUEUED
        assert factory.activations == []
        assert completions.runs == []


@pytest.mark.anyio
async def test_empty_context_scope_starts_once_and_stops_without_runtime(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            await execution.start(_OWNER)
            await execution.stop(_OWNER)
        assert factory.activations == []
        assert completions.runs == []
        assert (await contexts.snapshot(_OWNER)).record.title == "Personal"


@pytest.mark.anyio
async def test_queued_cancel_reports_canonical_terminal_without_constructing_runtime(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        await _cancel(contexts, CancellationMode.HARD)
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        canonical = (await contexts.snapshot(_OWNER)).run(RunId("run"))
        assert completions.runs[0] == canonical
        assert canonical.phase is RunPhase.CANCELLED
        assert factory.activations == []


@pytest.mark.anyio
async def test_actual_python_actor_executes_one_native_step_and_settles_run(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        state = await contexts.snapshot(_OWNER)
        run = state.run(RunId("run"))
        assert run.phase is RunPhase.SUCCEEDED
        assert len(executor.directives) == 1
        assert state.step(run.step_ids[0]).context_id == _OWNER
        assert factory.activations[0].run.invocation == run.invocation
        assert completions.closed_at_completion
        assert all(completions.closed_at_completion)


@pytest.mark.anyio
async def test_actor_reply_does_not_end_a_step_at_the_compute_budget(
    tmp_path: Path,
) -> None:
    config = StepExecutionConfig(
        runtime_operation_timeout_seconds=0.1, step_settlement_timeout_seconds=0.1
    )
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(block=True)
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            completions,
            owner=_OWNER,
            execution_config=config,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
                await anyio.sleep(0.3)
                executor.release.set()
                await completions.observed.wait()
        state = await contexts.snapshot(_OWNER)
        run = state.run(RunId("run"))
        assert run.phase is RunPhase.SUCCEEDED
        assert len(executor.directives) == len(run.step_ids) == 1
        step = state.step(run.step_ids[0])
        assert step.terminal_message_id == derive_step_terminal_message_id(
            step.started_message_id
        )


@pytest.mark.anyio
async def test_shutdown_bounds_a_healthy_actor_with_an_unfinished_step(
    tmp_path: Path,
) -> None:
    config = StepExecutionConfig(
        runtime_operation_timeout_seconds=0.05,
        decision_phase_timeout_seconds=0.05,
        compute_stop_grace_seconds=0.05,
        step_settlement_timeout_seconds=0.05,
    )
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(block=True)
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            completions,
            owner=_OWNER,
            execution_config=config,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
            stopped = False
            try:
                with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    async with anyio.create_task_group() as stopping:
                        stopping.start_soon(execution.stop, _OWNER)
                        stopping.start_soon(execution.stop, _OWNER)
                    await execution.stop(_OWNER)
                    stopped = True
                assert stopped, "Shutdown exceeded the complete Step settlement window"
                state = await contexts.snapshot(_OWNER)
                run = state.run(RunId("run"))
                assert state.step(run.step_ids[0]).terminal is None
                assert executor.closed.is_set()
                assert completions.runs == []
                interrupted_step = run.step_ids[0]
            finally:
                executor.release.set()
        recovered_executor = _Executor()
        recovered_completions = _Completions(recovered_executor)
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _ActorFactory(recovered_executor),
            recovered_completions,
            owner=_OWNER,
        ) as restarted:
            await restarted.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await recovered_completions.observed.wait()
            await _wait_for_run_phase(contexts, RunId("run"), RunPhase.SUCCEEDED)
        recovered = await contexts.snapshot(_OWNER)
        terminal = recovered.step(interrupted_step).terminal
        assert terminal is not None
        assert terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        # No code of the unfinished Step ran, so the same Run continued.
        assert terminal.interrupted_before_code
        assert recovered.run(RunId("run")).phase is RunPhase.SUCCEEDED
        assert recovered.run(RunId("run")).attempt == 1
        assert [run.invocation.run_id for run in recovered.runs] == [RunId("run")]
        assert len(recovered_executor.directives) == 1
        assert recovered_executor.directives[0].run.invocation.run_id == RunId("run")


@pytest.mark.anyio
async def test_shutdown_preserves_a_step_that_finishes_inside_its_window(
    tmp_path: Path,
) -> None:
    config = StepExecutionConfig(
        runtime_operation_timeout_seconds=0.1,
        decision_phase_timeout_seconds=0.1,
        compute_stop_grace_seconds=0.1,
        step_settlement_timeout_seconds=0.1,
    )
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(block=True)
        completions = _Completions(executor)

        async def finish_step() -> None:
            await anyio.sleep(0.05)
            executor.release.set()

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _ActorFactory(executor),
            completions,
            owner=_OWNER,
            execution_config=config,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
                async with anyio.create_task_group() as finishing:
                    finishing.start_soon(finish_step)
                    await execution.stop(_OWNER)
        state = await contexts.snapshot(_OWNER)
        run = state.run(RunId("run"))
        assert run.phase is RunPhase.SUCCEEDED
        terminal = state.step(run.step_ids[0]).terminal
        assert terminal is not None
        assert terminal.kind is StepTerminalKind.COMPLETED
        assert executor.close_calls == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode",
    [CancellationMode.HARD, CancellationMode.GRACEFUL, None],
    ids=["hard-cancel", "graceful-cancel", "host-stop"],
)
async def test_stopping_during_runtime_startup_cleans_up_and_releases_capacity(
    tmp_path: Path, mode: CancellationMode | None
) -> None:
    config = StepExecutionConfig(
        runtime_operation_timeout_seconds=0.05,
        decision_phase_timeout_seconds=0.05,
        compute_stop_grace_seconds=0.05,
        step_settlement_timeout_seconds=0.05,
    )
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        entered = anyio.Event()
        cleaned = anyio.Event()
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)

        @asynccontextmanager
        async def starting_factory(
            *, activation: RunActivation, filesystem: ContextFilesystemProjection
        ) -> AsyncIterator[PythonRuntimeActor]:
            if activation.run.invocation.run_id == RunId("run"):
                entered.set()
                try:
                    await anyio.sleep_forever()
                finally:
                    cleaned.set()
            async with factory(activation=activation, filesystem=filesystem) as actor:
                yield actor

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            starting_factory,
            completions,
            owner=_OWNER,
            execution_config=config,
            max_resident_tasks=1,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
                if mode is None:
                    await execution.stop(_OWNER)
                else:
                    await _cancel(contexts, mode)
                    await completions.observed.wait()
                await cleaned.wait()
            assert executor.directives == []
            state = await contexts.snapshot(_OWNER)
            original = state.run(RunId("run"))
            if mode is None:
                assert state.step(original.step_ids[0]).terminal is None
                assert completions.runs == []
                await _cancel(contexts, CancellationMode.HARD)
            else:
                assert original.phase is RunPhase.CANCELLED
                if mode is CancellationMode.GRACEFUL:
                    assert (
                        original.cancellation_mode_origin
                        is CancellationModeOrigin.ESCALATED
                    )

            # The same supervisor has only one slot: another Run can execute
            # only after the interrupted startup released its reservation.
            await _admit(contexts, "after-startup-stop")
            await execution.start(_OWNER)
            await _wait_for_external_run_phase(
                contexts, _OWNER, RunId("after-startup-stop"), RunPhase.SUCCEEDED
            )
            assert len(executor.directives) == 1
            assert factory.activations[0].run.invocation.run_id == RunId(
                "after-startup-stop"
            )


@pytest.mark.anyio
async def test_runtime_startup_does_not_spend_actor_admission_budget(
    tmp_path: Path,
) -> None:
    config = StepExecutionConfig(runtime_operation_timeout_seconds=0.02)
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)

        @asynccontextmanager
        async def slow_factory(
            *, activation: RunActivation, filesystem: ContextFilesystemProjection
        ) -> AsyncIterator[PythonRuntimeActor]:
            await anyio.sleep(0.06)
            async with factory(activation=activation, filesystem=filesystem) as actor:
                yield actor

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            slow_factory,
            completions,
            owner=_OWNER,
            execution_config=config,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        state = await contexts.snapshot(_OWNER)
        assert state.run(RunId("run")).phase is RunPhase.SUCCEEDED
        assert len(executor.directives) == 1


@pytest.mark.anyio
async def test_selected_filesystem_reaches_step_preparation_and_runtime_factory(
    tmp_path,
):
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        state = await contexts.snapshot(_OWNER)
        run = state.run(RunId("run"))
        selected = build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=_OWNER,
            context_id=_OWNER,
            run_id=run.invocation.run_id,
            roots=context_filesystem_roots(tmp_path, _OWNER),
            user_root=(context_filesystem_roots(tmp_path, _OWNER)).workspace,
        ).model_copy(update={"memory_root": tmp_path / "selected-memory"})

        async def filesystem(*, run: RunRecord):
            return selected

        prepared: list[ContextFilesystemProjection] = []

        def projection(*, run: RunRecord):
            return NativeExecutionProjection(prepared)

        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            completions,
            owner=_OWNER,
            filesystem=filesystem,
            projection_factory=projection,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        assert factory.filesystems == [selected]
        assert prepared == [selected]
        assert (await contexts.snapshot(_OWNER)).run(
            run.invocation.run_id
        ).phase is RunPhase.SUCCEEDED


@pytest.mark.anyio
async def test_changed_filesystem_closes_old_runtime_before_the_next_step(tmp_path):
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        state = await contexts.snapshot(_OWNER)
        run = state.run(RunId("run"))
        original = build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=_OWNER,
            context_id=_OWNER,
            run_id=run.invocation.run_id,
            roots=context_filesystem_roots(tmp_path, _OWNER),
            user_root=(context_filesystem_roots(tmp_path, _OWNER)).workspace,
        )
        narrowed = original.model_copy(
            update={"workspace_access": FileAccess.READ_ONLY}
        )
        executor = _Executor(continue_first=True)

        async def filesystem(*, run: RunRecord):
            return narrowed if executor.directives else original

        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            completions,
            owner=_OWNER,
            filesystem=filesystem,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        settled = (await contexts.snapshot(_OWNER)).run(run.invocation.run_id)
        assert settled.phase is RunPhase.SUCCEEDED
        assert len(settled.step_ids) == 2
        assert factory.filesystems == [original, narrowed]
        assert factory.closed_before_build == [False, True]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", [CancellationMode.GRACEFUL, CancellationMode.HARD])
async def test_running_cancel_waits_for_execution_cleanup_before_completion(
    tmp_path: Path, mode: CancellationMode
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(block=True, continue_first=True)
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
            await _cancel(contexts, mode)
            if mode is CancellationMode.GRACEFUL:
                assert (await contexts.snapshot(_OWNER)).run(
                    RunId("run")
                ).phase is RunPhase.CANCELLING
                executor.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        assert completions.runs[0].phase is RunPhase.CANCELLED
        assert completions.closed_at_completion
        assert all(completions.closed_at_completion)
        assert executor.closed.is_set()


class _LostExitReply:
    """Drop a real committed reply while retaining the real Actor and receipt."""

    def __init__(self, contexts: ContextSupervisor, *, refuse: bool = False) -> None:
        self.contexts = contexts
        self.commands: list[Command] = []
        self.refuse = refuse

    async def read_command_receipt(self, owner, command_id):
        return await self.contexts.read_command_receipt(owner, command_id)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return await self.contexts.snapshot(context_id)

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        return self.contexts.subscribe(context_id)

    def artifacts_for(self, context_id: ContextId) -> ContextActorArtifacts:
        return self.contexts.artifacts_for(context_id)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        if command.name == RECORD_STEP_EXIT:
            self.commands.append(command)
            if self.refuse:
                raise ValueError("Step exit refused by the boundary")
        receipt = await self.contexts.submit(context_id, command, deadline=deadline)
        if command.name == RECORD_STEP_EXIT and len(self.commands) == 1:
            raise TimeoutError("Committed exit reply was lost")
        return receipt


@pytest.mark.anyio
@pytest.mark.parametrize("refuse", [False, True])
@pytest.mark.parametrize("dead", [False, True])
async def test_dead_runtime_is_replaced_only_after_its_terminal_commit(
    tmp_path: Path, refuse: bool, dead: bool
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        proxy = _LostExitReply(contexts, refuse=refuse)

        class DeadFirstStep(_Executor):
            async def execute(self, directive, *, execution_deadline):
                if not self.directives:
                    self.directives.append(directive)
                    return StepExecutionReport(
                        exit=StepFailedExit(
                            kind=StepExitKind.FAILED,
                            error=StepError(
                                category=(
                                    ErrorCategory.SANDBOX_FAILED
                                    if dead
                                    else ErrorCategory.EXECUTION_FAILED
                                ),
                                location=(
                                    SANDBOX_DEATH_STEP_ERROR_LOCATION
                                    if dead
                                    else "agent.py:1"
                                ),
                                developer=DeveloperDiagnostic(
                                    summary=(
                                        SANDBOX_DEATH_STEP_ERROR_SUMMARY
                                        if dead
                                        else "ValueError: invalid input"
                                    )
                                ),
                                agent_sentence=SANDBOX_DEATH_STEP_ERROR_SUMMARY
                                if dead
                                else "ValueError: invalid input",
                            ),
                        ),
                        transition=RunContinue(),
                    )
                return await super().execute(
                    directive, execution_deadline=execution_deadline
                )

        executor = DeadFirstStep()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            proxy, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        state = await contexts.snapshot(_OWNER)
        run = state.run(RunId("run"))
        assert run.phase is (RunPhase.FAILED if refuse else RunPhase.SUCCEEDED)
        replaced = dead and not refuse
        assert len(factory.activations) == (2 if replaced else 1)
        assert factory.closed_before_build == ([False, True] if replaced else [False])
        assert len(executor.directives) == (1 if refuse else 2)
        if replaced:
            first_step = state.step(run.step_ids[0])
            replacement = factory.activations[1]
            assert replacement.run.step_ids == run.step_ids
            assert first_step.terminal is not None
            assert replacement.run.attempt == run.attempt


@pytest.mark.anyio
async def test_replacement_runtime_receives_the_last_committed_namespace(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        store = FilesystemNamespaceGenerationStore(tmp_path)

        class PublishedThenDead(_Executor):
            async def execute(self, directive, *, execution_deadline):
                if len(self.directives) == 0:
                    self.directives.append(directive)
                    reference = _write_generation(
                        store,
                        derive_step_terminal_message_id(
                            directive.step_started_message_id
                        ),
                        42,
                        derive_step_exit_command_id(directive.step_started_message_id),
                    )
                    preparation = BoundStepRuntimePreparationResolver(
                        access=contexts,
                        context_id=_OWNER,
                        instance_root=tmp_path,
                        filesystem=factory.filesystems[-1],
                        shown_root_index_grants=lambda run: (),
                    ).resolve(
                        CommittedStepExecution.model_validate(directive.model_dump())
                    )
                    output = StepOutput(value=None)
                    return StepExecutionReport(
                        exit=StepCompletedExit(
                            kind=StepExitKind.COMPLETED, output=output
                        ),
                        transition=RunContinue(),
                        execution=StepExecutionRecord(
                            execution_ms=0.0,
                            canonical_code="index = 42",
                            runtime_context=RecordedStepRuntimeContext.record(
                                preparation.portable_context()
                            ),
                            execution_result=output,
                            text_output="",
                        ),
                        namespace_manifest_sha256=reference.manifest_sha256,
                    )
                if len(self.directives) == 1:
                    self.directives.append(directive)
                    return StepExecutionReport(
                        exit=StepFailedExit(
                            kind=StepExitKind.FAILED,
                            error=StepError(
                                category=ErrorCategory.SANDBOX_FAILED,
                                location=SANDBOX_DEATH_STEP_ERROR_LOCATION,
                                developer=DeveloperDiagnostic(
                                    summary=SANDBOX_DEATH_STEP_ERROR_SUMMARY
                                ),
                                agent_sentence=SANDBOX_DEATH_STEP_ERROR_SUMMARY,
                            ),
                        ),
                        transition=RunContinue(),
                    )
                return await super().execute(
                    directive, execution_deadline=execution_deadline
                )

        executor = PublishedThenDead()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        restored: list[object] = []

        @asynccontextmanager
        async def restoring_factory(
            *, activation: RunActivation, filesystem: ContextFilesystemProjection
        ) -> AsyncIterator[PythonRuntimeActor]:
            if activation.recovery_generations:
                generation = store.read(
                    _OWNER,
                    RunId("run"),
                    tuple(
                        entry.generation for entry in activation.recovery_generations
                    ),
                )
                assert generation is not None
                payload = NamespaceGenerationPayload.model_validate(
                    decode_generation(generation.payload)
                )
                assert payload.value_graph is not None
                restored.append(load_namespace(payload.value_graph))
            async with factory(activation=activation, filesystem=filesystem) as actor:
                yield actor

        async def retained_front(
            *, state: ContextState, step_id: StepId
        ) -> RetainedDefinitionSegment | None:
            return None

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            restoring_factory,
            completions,
            owner=_OWNER,
            retained_front=retained_front,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        assert len(factory.activations) == 2
        replacement = factory.activations[1]
        assert {entry.run_id for entry in replacement.recovery_generations} == {
            RunId("run")
        }
        assert restored == [{"index": 42}]


@pytest.mark.anyio
@pytest.mark.parametrize("refuse", [False, True])
async def test_step_exit_retries_exact_command_and_fails_on_exhaustion(
    tmp_path: Path, refuse: bool
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        proxy = _LostExitReply(contexts, refuse=refuse)
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            proxy, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        state = await contexts.snapshot(_OWNER)
        run = state.run(RunId("run"))
        assert run.phase is (RunPhase.FAILED if refuse else RunPhase.SUCCEEDED)
        assert len(executor.directives) == 1
        assert len(proxy.commands) == (
            NATIVE_EXECUTION_CONFIG.max_kernel_recovery_attempts + 1 if refuse else 2
        )
        assert all(command == proxy.commands[0] for command in proxy.commands)
        step = state.step(run.step_ids[0])
        assert step.terminal is not None
        if refuse:
            assert run.error is not None
            assert run.error.developer.summary.startswith("Step exit was not recorded")


@pytest.mark.anyio
async def test_waiting_stops_release_residency_before_the_next_execution(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(wait=True)
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            await _wait_for_run_phase(contexts, RunId("run"), RunPhase.WAITING)
            await _admit(contexts, "queued")
            state = await _wait_for_run_phase(
                contexts, RunId("queued"), RunPhase.WAITING
            )
            assert state.run(RunId("run")).phase is RunPhase.WAITING
            assert state.run(RunId("run")).settled_at is not None
            assert len(factory.activations) == 2
            await _admit(contexts, "another-queued")
            after = await _wait_for_run_phase(
                contexts, RunId("another-queued"), RunPhase.WAITING
            )
            assert all(
                after.run(RunId(identity)).phase is RunPhase.WAITING
                for identity in ("run", "queued", "another-queued")
            )
            assert len(executor.directives) == len(factory.activations) == 3
        assert executor.close_calls == 3


@pytest.mark.anyio
async def test_concurrent_execution_starts_dispatch_one_canonical_step(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(block=True)
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            for _ in range(2):
                async with anyio.create_task_group() as starts:
                    starts.start_soon(execution.start, _OWNER)
                    starts.start_soon(execution.start, _OWNER)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await executor.started.wait()
                await anyio.wait_all_tasks_blocked()
                state = await contexts.snapshot(_OWNER)
                run = state.run(RunId("run"))
                assert len(state.steps_of(run.invocation.run_id)) == 1
                step = state.active_step(run.invocation.run_id)
                assert step is not None
                assert len(executor.directives) == len(factory.activations) == 1
                directive = executor.directives[0]
                assert (step.context_id, step.run_id, step.step_id, step.attempt) == (
                    _OWNER,
                    directive.run.invocation.run_id,
                    directive.step_id,
                    directive.attempt,
                )
            executor.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        settled = await contexts.snapshot(_OWNER)
        assert settled.run(RunId("run")).phase is RunPhase.SUCCEEDED
        assert len(settled.steps_of(RunId("run"))) == 1
        assert len(executor.directives) == len(factory.activations) == 1
        assert executor.close_calls == 1


@pytest.mark.anyio
async def test_settling_a_step_during_prior_completion_does_not_redispatch_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_started = anyio.Event()
    finish_step = anyio.Event()
    cleaning_prior = anyio.Event()
    finish_prior_cleanup = anyio.Event()
    completed = anyio.Event()
    requests: list[ExecuteCommittedStep] = []

    class WorkProjection(NativeExecutionProjection):
        async def data_plane(self, *, state, step, filesystem, settings):
            plane, assembly = await super().data_plane(
                state=state, step=step, filesystem=filesystem, settings=settings
            )
            return plane, assembly.model_copy(
                update={"work_items": build_dashboard_work_items(state.work)}
            )

    async with _context(tmp_path) as contexts:
        work_id = WorkItemId("progress")

        class Executor(_Executor):
            async def execute(self, directive, *, execution_deadline):
                requests.append(directive)
                if directive.run.invocation.run_id == RunId("current"):
                    starting = not work_started.is_set()
                    data = (
                        StartWorkItem(
                            work_item_id=work_id,
                            run_id=directive.run.invocation.run_id,
                            step_id=directive.step_id,
                            message_id=MessageId("work-started"),
                            occurred_at=_now(),
                        )
                        if starting
                        else CompleteWorkItem(
                            work_item_id=work_id,
                            run_id=directive.run.invocation.run_id,
                            step_id=directive.step_id,
                            message_id=MessageId("work-completed"),
                            occurred_at=_now(),
                        )
                    )
                    await contexts.submit(
                        _OWNER,
                        Command(
                            command_id=CommandId(str(data.message_id)),
                            name=START_WORK if starting else COMPLETE_WORK,
                            data=data,
                        ),
                        deadline=create_local_deadline(2),
                    )
                    if starting:
                        self.directives.append(directive)
                        work_started.set()
                        await finish_step.wait()
                        return StepExecutionReport(
                            exit=StepCompletedExit(
                                kind=StepExitKind.COMPLETED,
                                output=StepOutput(value=None),
                            ),
                            transition=RunContinue(),
                        )
                return await super().execute(
                    directive, execution_deadline=execution_deadline
                )

        async def complete(run):
            if (
                run.invocation.run_id == RunId("prior")
                and work_started.is_set()
                and not cleaning_prior.is_set()
            ):
                cleaning_prior.set()
                await finish_prior_cleanup.wait()
            if run.invocation.run_id == RunId("current"):
                completed.set()

        executor = Executor(wait_first=True)
        await _admit(contexts, "prior")
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _ActorFactory(executor),
            complete,
            owner=_OWNER,
            projection_factory=lambda *, run: WorkProjection(),
        ) as execution:
            await execution.start(_OWNER)
            await _wait_for_run_phase(contexts, RunId("prior"), RunPhase.WAITING)
            await contexts.submit(
                _OWNER,
                Command(
                    command_id=CommandId("create-work"),
                    name=CREATE_WORK,
                    data=CreateWorkItem(
                        context_id=_OWNER,
                        work_item_id=work_id,
                        goal="Record the work transition.",
                        initial_refs=(),
                        origin=WorkItemOrigin.RUNTIME,
                        message_id=MessageId("work-created"),
                        occurred_at=_now(),
                    ),
                ),
                deadline=create_local_deadline(2),
            )
            await _admit(contexts, "current")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await cleaning_prior.wait()
                first = executor.directives[-1]
                assert first.dashboard_assembly.work_items[0].item.phase == "ready"
                during = await contexts.snapshot(_OWNER)
                assert during.active_step(RunId("current")).step_id == first.step_id
                finish_step.set()
                subscription = contexts.subscribe(_OWNER)
                try:
                    while (await contexts.snapshot(_OWNER)).step(
                        first.step_id
                    ).terminal is None:
                        await subscription.receive()
                finally:
                    await subscription.aclose()
                await anyio.wait_all_tasks_blocked()
                finish_prior_cleanup.set()
                await anyio.wait_all_tasks_blocked()
                assert (
                    sum(
                        request.step_started_message_id == first.step_started_message_id
                        for request in requests
                    )
                    == 1
                ), [
                    request.dashboard_assembly.work_items[0].item.phase
                    for request in requests
                    if request.step_started_message_id == first.step_started_message_id
                ]
                await completed.wait()
            state = await contexts.snapshot(_OWNER)
            current_steps = state.steps_of(RunId("current"))
            assert len(current_steps) == 2
            assert current_steps[0].step_id == first.step_id
            assert current_steps[1].step_id != first.step_id
            assert all(step.terminal is not None for step in current_steps)
            assert state.run(RunId("current")).phase is RunPhase.SUCCEEDED
            terminals = await contexts.read_by_name(
                _OWNER, STEP_EXIT_RECORDED, after=LogPosition(0), limit=10
            )
            assert (
                sum(
                    message.data.step_id == first.step_id for _, _, message in terminals
                )
                == 1
            )


async def _absent_retained_front(
    *, state: ContextState, step_id: StepId
) -> RetainedDefinitionSegment | None:
    return None


@pytest.mark.anyio
async def test_a_waiting_context_wakes_in_a_fresh_python_residency(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owner, first_id = await _admit_external_run(
            opened, idempotency_key="fresh-residency"
        )
        executor = _Executor(wait_first=True)
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            factory,
            completions,
            owner=owner,
            configurations=opened.configurations,
            retained_front=_absent_retained_front,
        ) as execution:
            await execution.start(owner)
            waiting = await _wait_for_external_run_phase(
                opened.contexts, owner, first_id, RunPhase.WAITING
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.closed.wait()
            assert waiting.active_step(first_id) is None
            assert len(factory.activations) == executor.close_calls == 1
            wake_id = MessageId("fresh-residency-wake")
            await opened.commands.submit(
                owner,
                Command(
                    command_id=CommandId("fresh-residency-post"),
                    name=POST_MESSAGE,
                    data=PostCommunicationMessage(
                        channel_id=operator_channel_id(owner),
                        sender_endpoint_id=dashboard_endpoint_id(owner),
                        content=TextMessageContent(
                            kind=MessageContentKind.TEXT, text="Continue"
                        ),
                        attachments=(),
                        message_id=wake_id,
                        occurred_at=_now(),
                        reply_to=None,
                        origin=None,
                    ),
                ),
                deadline=create_local_deadline(2),
            )
            await opened.conversation.dispatch_pending_context_conversation(owner)
            admitted = await opened.contexts.snapshot(owner)
            second_id = admitted.runs[-1].invocation.run_id
            assert second_id != first_id
            settled = await _wait_for_external_run_phase(
                opened.contexts, owner, second_id, RunPhase.SUCCEEDED
            )
            assert settled.run(first_id).phase is RunPhase.WAITING
            assert (
                settled.run(second_id).invocation.communication_origin.message_id
                == wake_id
            )
            first, second = settled.steps
            assert (first.seq, second.seq) == (0, 1)
            assert (first.run_id, second.run_id) == (first_id, second_id)
            assert wake_id in second.inbox_message_ids
        assert (
            len(executor.directives)
            == len(factory.activations)
            == executor.close_calls
            == 2
        )


async def _wait_for_run_phase(
    contexts: ContextSupervisor, run_id: RunId, phase: RunPhase
) -> ContextState:
    subscription = contexts.subscribe(_OWNER)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                state = await contexts.snapshot(_OWNER)
                if state.run(run_id).phase is phase:
                    return state
                await subscription.receive()
    finally:
        await subscription.aclose()


@pytest.mark.anyio
async def test_pause_settles_residency_and_resume_uses_a_new_execution(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(block=True, continue_first=True)
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
            for action in (ContextControlAction.PAUSE, ContextControlAction.RESUME):
                current = await contexts.snapshot(_OWNER)
                await contexts.submit(
                    _OWNER,
                    Command(
                        command_id=CommandId(f"control-{action}"),
                        name=CONTROL_CONTEXT,
                        data=ControlContext(
                            context_id=_OWNER,
                            expected_revision=current.record.control_revision,
                            action=action,
                            message_id=MessageId(f"controlled-{action}"),
                            occurred_at=_now(),
                            source=_SOURCE,
                        ),
                    ),
                    deadline=create_local_deadline(2),
                )
                if action is ContextControlAction.PAUSE:
                    executor.release.set()
                    paused = await _wait_for_run_phase(
                        contexts, RunId("run"), RunPhase.PAUSED
                    )
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await executor.closed.wait()
                    assert paused.record.paused
                    assert paused.active_step(RunId("run")) is None
                    assert paused.run(RunId("run")).settled_at is not None
                    assert executor.close_calls == 1
            await _admit(contexts, "resumed-execution")
            settled = await _wait_for_run_phase(
                contexts, RunId("resumed-execution"), RunPhase.SUCCEEDED
            )
            assert not settled.record.paused
            assert settled.run(RunId("run")).phase is RunPhase.PAUSED
            assert (
                len(settled.steps_of(RunId("run")))
                == len(settled.steps_of(RunId("resumed-execution")))
                == 1
            )
            assert tuple(step.seq for step in settled.steps) == (0, 1)
        assert len(factory.activations) == executor.close_calls == 2


@pytest.mark.anyio
async def test_startup_recovers_interrupted_step_without_executing_history(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        command_id = CommandId("start-before-crash")
        await contexts.submit(
            _OWNER,
            Command(
                command_id=command_id,
                name=START_RUN,
                data=StartRun(
                    context_id=_OWNER,
                    run_id=RunId("run"),
                    message_id=MessageId("started-before-crash"),
                    occurred_at=OccurredAt(time()),
                    source=_SOURCE,
                    opening_facts=RunOpeningFacts(),
                    opening_brief_message_ids=opening_brief_message_ids(command_id),
                ),
            ),
            deadline=create_local_deadline(2),
        )
        state = await contexts.snapshot(_OWNER)
        lane = pending_lane_from(contexts.artifacts_for(_OWNER).message_definitions)
        run = state.run(RunId("run"))
        await contexts.submit(
            _OWNER,
            Command(
                command_id=CommandId("step-before-crash"),
                name=START_STEP,
                data=StartStep(
                    context_id=_OWNER,
                    run_id=RunId("run"),
                    step_id=StepId("interrupted"),
                    seq=StepSeq(0),
                    attempt=1,
                    inbox_message_ids=pending_inbox_ids_for_mode(
                        state, run, StepMode.NORMAL, lane
                    ),
                    wake_message_ids=next_step_wake_message_ids(
                        state,
                        run,
                        lane,
                        contexts.artifacts_for(_OWNER).message_definitions,
                    ),
                    retained_turn_window=RetainedTurnWindow.jumping(
                        bound=2, ceiling=4, floor=0
                    ),
                    message_id=MessageId("step-started-before-crash"),
                    occurred_at=OccurredAt(time()),
                    source=_SOURCE,
                ),
            ),
            deadline=create_local_deadline(2),
        )
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
            await _wait_for_run_phase(contexts, RunId("run"), RunPhase.SUCCEEDED)
        recovered = await contexts.snapshot(_OWNER)
        # The interrupted Step's code never began, so its Run is not failed
        # or replaced: the same Run continues with a fresh Step.
        canonical = recovered.run(RunId("run"))
        assert canonical.phase is RunPhase.SUCCEEDED
        assert canonical.attempt == 1
        assert canonical.error is None
        assert canonical.system_recovery_restarts == 0
        assert [run.invocation.run_id for run in recovered.runs] == [RunId("run")]
        interrupted = recovered.step(StepId("interrupted")).terminal
        assert interrupted is not None
        assert interrupted.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        assert interrupted.interrupted_before_code
        assert len(executor.directives) == 1
        assert executor.directives[0].attempt == 1
        assert executor.directives[0].run.invocation.run_id == RunId("run")
        assert executor.directives[0].step_id != StepId("interrupted")


@pytest.mark.anyio
async def test_runtime_construction_failure_settles_run_without_losing_completion(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor()
        factory = _ActorFactory(executor, fail_build=True)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        run = (await contexts.snapshot(_OWNER)).run(RunId("run"))
        assert run.phase is RunPhase.FAILED
        assert run.error is not None
        assert executor.directives == []


@dataclass
class _Clock:
    now: OccurredAt

    def __call__(self) -> OccurredAt:
        return self.now


@pytest.mark.anyio
async def test_graceful_cancellation_escalates_at_the_declared_clock_bound(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor(block=True)
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        clock = _Clock(OccurredAt(time()))
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER, clock=clock
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await executor.started.wait()
            await _cancel(contexts, CancellationMode.GRACEFUL)
            cancelling = (await contexts.snapshot(_OWNER)).run(RunId("run"))
            assert cancelling.phase is RunPhase.CANCELLING
            clock.now = OccurredAt(
                float(cancelling.transitioned_at)
                + NATIVE_EXECUTION_CONFIG.cancellation_escalation_seconds
            )
            await _admit(contexts, "queued")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        run = (await contexts.snapshot(_OWNER)).run(RunId("run"))
        assert run.phase is RunPhase.CANCELLED
        assert run.cancellation_mode is CancellationMode.HARD
        assert run.cancellation_mode_origin is CancellationModeOrigin.ESCALATED
        assert executor.closed.is_set()


def _write_generation(
    store: FilesystemNamespaceGenerationStore,
    terminal: MessageId,
    index: int,
    command_id: CommandId,
) -> NamespaceGenerationRef:
    payload = dump_namespace({"index": index})
    return store.write_generation(
        _OWNER,
        RunId("run"),
        NamespaceGenerationManifest(
            step_terminal_message_id=terminal,
            committed_command_id=command_id,
            value_graph=AvailableNamespaceValueGraph(
                payload_size=len(payload),
                checksum=NamespacePayloadChecksum(sha256(payload).hexdigest()),
                payload=payload,
            ),
            handle_bindings=(),
            observation=AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            ),
        ),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "phase", [RunPhase.WAITING, RunPhase.FAILED, RunPhase.SUCCEEDED]
)
@pytest.mark.parametrize("keep", [1, 3])
async def test_current_state_prunes_real_generations_after_coalesced_step_history(
    tmp_path: Path, phase: RunPhase, keep: int
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        start_id = CommandId("generation-run-start")
        await contexts.submit(
            _OWNER,
            Command(
                command_id=start_id,
                name=START_RUN,
                data=StartRun(
                    context_id=_OWNER,
                    run_id=RunId("run"),
                    message_id=MessageId("generation-run-started"),
                    occurred_at=_now(),
                    source=_SOURCE,
                    opening_facts=RunOpeningFacts(),
                    opening_brief_message_ids=opening_brief_message_ids(start_id),
                ),
            ),
            deadline=create_local_deadline(2),
        )
        store = FilesystemNamespaceGenerationStore(tmp_path)
        references = []
        for index in range(5):
            state = await contexts.snapshot(_OWNER)
            run = state.run(RunId("run"))
            lane = pending_lane_from(contexts.artifacts_for(_OWNER).message_definitions)
            started = MessageId(f"generation-step-{index}-started")
            step_id = StepId(f"generation-step-{index}")
            await contexts.submit(
                _OWNER,
                Command(
                    command_id=CommandId(f"generation-step-{index}"),
                    name=START_STEP,
                    data=StartStep(
                        context_id=_OWNER,
                        run_id=RunId("run"),
                        step_id=step_id,
                        seq=StepSeq(index),
                        attempt=1,
                        inbox_message_ids=pending_inbox_ids_for_mode(
                            state, run, StepMode.NORMAL, lane
                        ),
                        wake_message_ids=next_step_wake_message_ids(
                            state,
                            run,
                            lane,
                            contexts.artifacts_for(_OWNER).message_definitions,
                        ),
                        retained_turn_window=RetainedTurnWindow.jumping(
                            bound=2, ceiling=4, floor=0
                        ),
                        message_id=started,
                        occurred_at=_now(),
                        source=_SOURCE,
                    ),
                ),
                deadline=create_local_deadline(2),
            )
            reference = _write_generation(
                store,
                derive_step_terminal_message_id(started),
                index,
                derive_step_exit_command_id(started),
            )
            references.append(reference)
            value = (
                python_value_ref(str(step_id), "return")
                if index == 4 and phase is RunPhase.SUCCEEDED
                else None
            )
            transition = (
                (
                    RunWait(message_ids=())
                    if phase is RunPhase.WAITING
                    else RunFail(
                        error=RunFailure(
                            category=ErrorCategory.POLICY_DENIED,
                            developer=DeveloperDiagnostic(summary="Stopped"),
                            agent_sentence="Stopped",
                            exit_code=1,
                        ),
                        origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
                    )
                    if phase is RunPhase.FAILED
                    else RunReturn(value=value)
                )
                if index == 4
                else RunContinue()
            )
            await contexts.submit(
                _OWNER,
                Command(
                    command_id=derive_step_exit_command_id(started),
                    name=RECORD_STEP_EXIT,
                    data=RecordStepExit(
                        context_id=_OWNER,
                        run_id=RunId("run"),
                        step_id=step_id,
                        attempt=1,
                        terminal=StepTerminal(
                            kind=StepTerminalKind.COMPLETED,
                            output=StepOutput(value=value),
                            error=None,
                            namespace_manifest_sha256=reference.manifest_sha256,
                        ),
                        transition=transition,
                        message_id=reference.step_terminal_message_id,
                        occurred_at=_now(),
                        source=_SOURCE,
                    ),
                ),
                deadline=create_local_deadline(2),
            )
        orphan = _write_generation(
            store, MessageId("uncommitted-orphan"), 99, CommandId("uncommitted")
        )
        before = await contexts.snapshot(_OWNER)
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts, tmp_path, factory, completions, owner=_OWNER, generation_keep=keep
        ) as execution:
            await execution.start(_OWNER)
            await execution.stop(_OWNER)
        after = await contexts.snapshot(_OWNER)
        assert after == before
        # Settled or not, the lineage's newest `keep` survive: the head where it
        # was published, the rest in the Context's cache entry.
        head, demoted = references[-1], references[-keep:-1]
        for reference in (*references, orphan):
            terminal = reference.step_terminal_message_id
            published = namespace_generation_dir(tmp_path, _OWNER, terminal)
            waiting = demoted_namespace_generation_dir(tmp_path, _OWNER, terminal)
            assert published.is_dir() is (reference == head)
            assert waiting.is_dir() is (reference in demoted)
        assert factory.activations == []


@pytest.mark.anyio
async def test_step_admission_keeps_its_enabling_fact_time_across_reply_loss(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        clock = _Clock(OccurredAt(time() + 100))

        def ticking_clock() -> OccurredAt:
            clock.now = OccurredAt(float(clock.now) + 1)
            return clock.now

        class LostAdmissionReply(_LostExitReply):
            def __init__(self):
                super().__init__(contexts)
                self.admissions: list[Command] = []
                self.enabler: tuple[MessageId, OccurredAt] | None = None

            async def submit(self, context_id, command, *, deadline):
                if command.name != START_STEP:
                    return await contexts.submit(context_id, command, deadline=deadline)
                self.admissions.append(command)
                state = await contexts.snapshot(context_id)
                run = state.run(RunId("run"))
                assert run.transition_message_id is not None
                assert run.transitioned_at is not None
                self.enabler = (run.transition_message_id, run.transitioned_at)
                receipt = await contexts.submit(context_id, command, deadline=deadline)
                if len(self.admissions) == 1:
                    clock.now = OccurredAt(float(clock.now) + 100)
                    raise TimeoutError("Committed admission reply was lost")
                return receipt

        proxy = LostAdmissionReply()
        executor = _Executor()
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            proxy,
            tmp_path,
            _ActorFactory(executor),
            completions,
            owner=_OWNER,
            clock=ticking_clock,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        assert len(proxy.admissions) == 2
        assert proxy.admissions[0] == proxy.admissions[1]
        assert proxy.enabler is not None
        enabler = await contexts.message(_OWNER, proxy.enabler[0])
        assert enabler.meta.at == proxy.enabler[1]
        state = await contexts.snapshot(_OWNER)
        step = state.steps_of(RunId("run"))[0]
        assert step.started_at == enabler.meta.at
        assert isinstance(proxy.admissions[0].data, StartStep)
        assert proxy.admissions[0].data.occurred_at == enabler.meta.at
        assert clock.now != enabler.meta.at


async def _wait_for_external_run_phase(
    contexts: ContextSupervisor, context_id: ContextId, run_id: RunId, phase: RunPhase
) -> ContextState:
    subscription = contexts.subscribe(context_id)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                state = await contexts.snapshot(context_id)
                if state.run(run_id).phase is phase:
                    return state
                await subscription.receive()
    finally:
        await subscription.aclose()


async def _admit_external_run(
    opened: NativeExternalRuns, *, idempotency_key: str
) -> tuple[ContextId, RunId]:
    response = await opened.client.post(
        "/api/v1/contexts",
        headers={"Idempotency-Key": idempotency_key},
        json={
            "instructions": "Exercise Context residency",
            "spec": {
                "model_id": "model",
                "mcp_servers": [],
                "sandbox": "workspace-write",
            },
        },
    )
    assert response.status_code == 200, response.text
    created = ContextCreated.model_validate_json(response.content)
    await opened.conversation.dispatch_pending_context_conversation(created.context_id)
    initial = await opened.contexts.snapshot(created.context_id)
    return created.context_id, initial.runs[0].invocation.run_id


@pytest.mark.anyio
async def test_waiting_execution_releases_global_capacity_before_another_context(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        warm_context, warm_run = await _admit_external_run(
            opened, idempotency_key="global-warm-run"
        )
        queued_context, queued_run = await _admit_external_run(
            opened, idempotency_key="global-queued-run"
        )
        warm_executor = _Executor(wait_first=True)
        queued_executor = _Executor(block=True)
        factories = {
            warm_run: _ActorFactory(warm_executor),
            queued_run: _ActorFactory(queued_executor),
        }
        completed = {warm_run: anyio.Event(), queued_run: anyio.Event()}

        @asynccontextmanager
        async def runtime(
            *, activation: RunActivation, filesystem: ContextFilesystemProjection
        ) -> AsyncIterator[PythonRuntimeActor]:
            factory = factories[activation.run.invocation.run_id]
            async with factory(activation=activation, filesystem=filesystem) as actor:
                yield actor

        async def complete(run: RunRecord) -> None:
            completed[run.invocation.run_id].set()

        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            runtime,
            complete,
            owner=warm_context,
            configurations=opened.configurations,
            max_resident_tasks=1,
        ) as execution:
            await execution.start(warm_context)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await warm_executor.started.wait()
            waiting = await _wait_for_external_run_phase(
                opened.contexts, warm_context, warm_run, RunPhase.WAITING
            )
            assert waiting.active_step(warm_run) is None
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await warm_executor.closed.wait()
            assert warm_executor.close_calls == 1

            await execution.start(queued_context)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await queued_executor.started.wait()

            assert warm_executor.close_calls == 1
            assert len(factories[warm_run].activations) == 1
            assert len(factories[queued_run].activations) == 1
            assert (await opened.contexts.snapshot(warm_context)).run(
                warm_run
            ).phase is RunPhase.WAITING
            active = await opened.contexts.snapshot(queued_context)
            assert active.run(queued_run).phase is RunPhase.RUNNING
            assert active.active_step(queued_run) is not None

            queued_executor.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed[queued_run].wait()


@pytest.mark.anyio
async def test_global_capacity_keeps_an_active_run_until_its_step_settles(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        active_context, active_run = await _admit_external_run(
            opened, idempotency_key="global-active-run"
        )
        waiting_context, waiting_run = await _admit_external_run(
            opened, idempotency_key="global-waiting-run"
        )
        active_executor = _Executor(block=True)
        waiting_executor = _Executor(block=True)
        factories = {
            active_run: _ActorFactory(active_executor),
            waiting_run: _ActorFactory(waiting_executor),
        }
        completed = {active_run: anyio.Event(), waiting_run: anyio.Event()}

        @asynccontextmanager
        async def runtime(
            *, activation: RunActivation, filesystem: ContextFilesystemProjection
        ) -> AsyncIterator[PythonRuntimeActor]:
            factory = factories[activation.run.invocation.run_id]
            async with factory(activation=activation, filesystem=filesystem) as actor:
                yield actor

        async def complete(run: RunRecord) -> None:
            completed[run.invocation.run_id].set()

        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            runtime,
            complete,
            owner=active_context,
            configurations=opened.configurations,
            max_resident_tasks=1,
        ) as execution:
            await execution.start(active_context)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await active_executor.started.wait()
            await execution.start(waiting_context)
            waiting = await _wait_for_external_run_phase(
                opened.contexts, waiting_context, waiting_run, RunPhase.RUNNING
            )
            await anyio.wait_all_tasks_blocked()

            assert waiting.active_step(waiting_run) is None
            assert factories[waiting_run].activations == []
            assert not waiting_executor.started.is_set()
            assert active_executor.close_calls == 0
            assert (await opened.contexts.snapshot(active_context)).active_step(
                active_run
            ) is not None

            active_executor.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed[active_run].wait()
                await waiting_executor.started.wait()

            assert active_executor.close_calls == 1
            active = await opened.contexts.snapshot(active_context)
            assert active.run(active_run).phase is RunPhase.SUCCEEDED
            assert len(factories[waiting_run].activations) == 1

            waiting_executor.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completed[waiting_run].wait()


@pytest.mark.anyio
@pytest.mark.parametrize("lose_reply", [False, True])
async def test_step_admission_includes_input_committed_after_candidate_planning(
    tmp_path: Path, lose_reply: bool
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owner, run_id = await _admit_external_run(
            opened, idempotency_key="input-during-step-admission"
        )
        resources = ContextResourceServices(
            tmp_path, opened.contexts, lambda: create_local_deadline(5)
        )

        class SourceReads:
            async def current(self, context_id):
                return (await self.snapshot(context_id)).current_view()

            async def snapshot(self, context_id):
                return await opened.contexts.snapshot(context_id)

            async def get_message(self, context_id, message_id):
                return await opened.contexts.get_message(context_id, message_id)

            def context_resource_service(self, context_id):
                return resources(context_id)

        admission = ContextStepAdmission(
            contexts=opened.contexts,
            commands=opened.commands,
            coordinator=opened.coordinator,
            configurations=opened.configurations,
            references=ContextReferenceDelivery(
                exports=ContextExportReads(
                    port=SourceReads(), coordinator=opened.coordinator
                ),
                inputs=ContextReferenceInputs(tmp_path),
            ),
            deadline=lambda: create_local_deadline(5),
        )
        candidate_ready = anyio.Event()
        release = anyio.Event()
        candidates: list[StartStep] = []

        async def gated_admission(
            command: Command,
            *,
            replan: Callable[[ContextState], StartStep] | None = None,
        ):
            assert isinstance(command.data, StartStep)
            candidates.append(command.data)
            candidate_ready.set()
            await release.wait()
            receipt = await admission(command, replan=replan)
            if lose_reply and len(candidates) == 1:
                raise TimeoutError("Committed fresh admission reply was lost")
            return receipt

        executor = _Executor()
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            _ActorFactory(executor),
            completions,
            owner=owner,
            configurations=opened.configurations,
            retained_front=_absent_retained_front,
            step_admission=gated_admission,
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await candidate_ready.wait()
            wake_id = MessageId("input-before-held-step-plan")
            assert wake_id not in candidates[0].inbox_message_ids
            await opened.commands.submit(
                owner,
                Command(
                    command_id=CommandId("post-before-held-step-plan"),
                    name=POST_MESSAGE,
                    data=PostCommunicationMessage(
                        channel_id=operator_channel_id(owner),
                        sender_endpoint_id=dashboard_endpoint_id(owner),
                        content=TextMessageContent(
                            kind=MessageContentKind.TEXT,
                            text="Arrived during admission",
                        ),
                        attachments=(),
                        message_id=wake_id,
                        occurred_at=_now(),
                        reply_to=None,
                        origin=None,
                    ),
                ),
                deadline=create_local_deadline(5),
            )
            await opened.conversation.dispatch_pending_context_conversation(owner)
            release.set()
            settled = await _wait_for_external_run_phase(
                opened.contexts, owner, run_id, RunPhase.SUCCEEDED
            )
            steps = settled.steps_of(run_id)
            assert len(steps) == len(executor.directives) == 1
            assert steps[0].inbox_message_ids.count(wake_id) == 1
            assert steps[0].wake_message_ids.count(wake_id) == 1
            assert len(candidates) == (2 if lose_reply else 1)
            if lose_reply:
                assert candidates[1].inbox_message_ids == steps[0].inbox_message_ids


class _Diagnostics:
    def __init__(self) -> None:
        self.published: list[RuntimeDiagnosticDraft] = []

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        self.published.append(
            diagnostic,
        )


@pytest.mark.anyio
async def test_a_crashed_execution_loop_is_reported_and_restarted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loop that fails after it started is stated, replaced, and serves its run."""

    crashes = 0
    run_loop = ContextRunLoop.run

    async def crash_once(
        self: ContextRunLoop, *, task_status=anyio.TASK_STATUS_IGNORED
    ) -> None:
        nonlocal crashes
        if crashes == 0:
            crashes += 1
            task_status.started()
            await anyio.lowlevel.checkpoint()
            raise RuntimeError("execution loop defect")
        return await run_loop(self, task_status=task_status)

    monkeypatch.setattr(ContextRunLoop, "run", crash_once)
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        diagnostics = _Diagnostics()
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            completions,
            owner=_OWNER,
            diagnostics=diagnostics,
            restart_policy=ObserverRestartPolicy(
                attempts=2, first_delay_seconds=0.01, stable_seconds=300.0
            ),
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        run = (await contexts.snapshot(_OWNER)).run(RunId("run"))
        assert run.phase is RunPhase.SUCCEEDED
        (diagnostic,) = diagnostics.published
        assert diagnostic.code is RuntimeDiagnosticCode.CONTEXT_EXECUTION_FAILED
        assert diagnostic.context_id == _OWNER


@pytest.mark.anyio
async def test_an_execution_loop_failing_past_the_bound_is_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the restart bound the Context's execution stays unavailable and says so."""

    async def always_crash(
        self: ContextRunLoop, *, task_status=anyio.TASK_STATUS_IGNORED
    ) -> None:
        task_status.started()
        await anyio.lowlevel.checkpoint()
        raise RuntimeError("execution loop defect")

    monkeypatch.setattr(ContextRunLoop, "run", always_crash)
    async with _context(tmp_path) as contexts:
        diagnostics = _Diagnostics()
        executor = _Executor()
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _ActorFactory(executor),
            _Completions(executor),
            owner=_OWNER,
            diagnostics=diagnostics,
            restart_policy=ObserverRestartPolicy(
                attempts=1, first_delay_seconds=0.01, stable_seconds=300.0
            ),
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(diagnostics.published) < 2:
                    await anyio.sleep(0.01)
            with pytest.raises(RuntimeError):
                await execution.start(_OWNER)
        assert [item.code for item in diagnostics.published] == [
            RuntimeDiagnosticCode.CONTEXT_EXECUTION_FAILED,
            RuntimeDiagnosticCode.CONTEXT_EXECUTION_FAILED,
        ]


@pytest.mark.anyio
async def test_deterministic_step_preparation_failure_stops_without_retry(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        preparations: list[RunId] = []

        def projection(*, run: RunRecord) -> NativeExecutionProjection:
            preparations.append(run.invocation.run_id)
            raise ValueError("Invalid committed compaction source")

        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            factory,
            completions,
            owner=_OWNER,
            projection_factory=projection,
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        state = await contexts.snapshot(_OWNER)
        run = state.run(RunId("run"))
        assert run.phase is RunPhase.FAILED
        assert preparations == [run.invocation.run_id]
        assert not executor.directives
        step = state.step(run.step_ids[0])
        assert step.terminal is not None
        assert step.terminal.kind is StepTerminalKind.ERROR


async def _delegate_from_code(
    contexts: ContextSupervisor,
    conversation: ContextConversationDispatcher,
    claim: CodeRunClaim,
    identity: str,
    request: ContextDelegateRequest,
) -> WorkItemRecord:
    """Delegate through the operation a running CodeRun's syscall records."""

    now = OccurredAt(time())
    origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
    operation_id = OperationId(identity)
    await contexts.submit(
        claim.context_id,
        Command(
            command_id=CommandId(f"request-{identity}"),
            name=RECORD_SYSCALL_REQUEST,
            data=RecordSyscallRequest(
                operation_id=operation_id,
                context_id=claim.context_id,
                run_id=None,
                origin=origin,
                request=SyscallRequest(
                    name=SyscallName(ContextHostOperation.DELEGATE),
                    arguments=request.model_dump(mode="json"),
                    result_authority=MessageAuthority.RUNTIME,
                ),
                message_id=MessageId(f"requested-{identity}"),
                occurred_at=now,
                deadline_at=None,
                host_handle_source_operation_id=None,
            ),
        ),
        deadline=create_local_deadline(2),
    )
    await contexts.submit(
        claim.context_id,
        Command(
            command_id=CommandId(f"started-{identity}"),
            name=RECORD_SYSCALL_EXECUTION_STARTED,
            data=RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=MessageId(f"started-{identity}"),
                occurred_at=now,
            ),
        ),
        deadline=create_local_deadline(2),
    )
    return await conversation.delegate_from_code_operation(
        claim.context_id, origin, operation_id, request
    )


async def _record_unsettled_code_effects(
    contexts: ContextSupervisor, claim: CodeRunClaim, now: OccurredAt
) -> None:
    for identity in ("started-effect", "pending-effect"):
        await contexts.submit(
            _OWNER,
            Command(
                command_id=CommandId(f"request-{identity}"),
                name=RECORD_SYSCALL_REQUEST,
                data=RecordSyscallRequest(
                    operation_id=OperationId(identity),
                    context_id=_OWNER,
                    run_id=None,
                    origin=CodeRunOperationOrigin(claim_message_id=claim.claim_id),
                    request=SyscallRequest(
                        name=SyscallName("shell.execute"),
                        arguments={"n": 1},
                        result_authority=MessageAuthority.RUNTIME,
                    ),
                    message_id=MessageId(f"requested-{identity}"),
                    occurred_at=now,
                    deadline_at=None,
                    host_handle_source_operation_id=None,
                ),
            ),
            deadline=create_local_deadline(2),
        )
    await contexts.submit(
        _OWNER,
        Command(
            command_id=CommandId("started-effect"),
            name=RECORD_SYSCALL_EXECUTION_STARTED,
            data=RecordSyscallExecutionStarted(
                operation_id=OperationId("started-effect"),
                message_id=MessageId("started-effect"),
                occurred_at=now,
            ),
        ),
        deadline=create_local_deadline(2),
    )


async def test_code_run_claim_and_queue_survive_context_restart(tmp_path: Path) -> None:
    now = OccurredAt(time())
    pending = tuple(
        CodeRunSubmission(
            context_id=_OWNER,
            code_run_id=CodeRunId(identity),
            canonical_code="args['value']",
            inputs=CodeRuntimePreparation(
                args=encoded_python_value({"value": identity})
            ),
        )
        for identity in ("first", "second")
    )
    submissions = tuple(
        Command(
            command_id=CommandId(f"submit-{item.code_run_id}"),
            name=SUBMIT_CODE_RUN,
            data=SubmitCodeRun(
                message_id=MessageId(f"submitted-{item.code_run_id}"),
                occurred_at=now,
                source=_SOURCE,
                submission=item,
            ),
        )
        for item in pending
    )
    claim = CodeRunClaim(
        code_run_id=pending[0].code_run_id,
        context_id=_OWNER,
        claim_id=MessageId("claim-first"),
    )
    async with _context(tmp_path) as contexts:
        first = await contexts.submit(
            _OWNER, submissions[0], deadline=create_local_deadline(2)
        )
        await contexts.submit(_OWNER, submissions[1], deadline=create_local_deadline(2))
        await contexts.submit(
            _OWNER,
            Command(
                command_id=CommandId("claim-first"),
                name=CLAIM_CODE_RUN,
                data=ClaimCodeRun(
                    message_id=claim.claim_id,
                    occurred_at=now,
                    source=_SOURCE,
                    claim=claim,
                ),
            ),
            deadline=create_local_deadline(2),
        )

        await _record_unsettled_code_effects(contexts, claim, now)

    async with _context(tmp_path) as contexts:
        recovered = (await contexts.snapshot(_OWNER)).code_runs
        assert recovered.pending == tuple(
            item.model_copy(update={"submitted_at": now}) for item in pending
        )
        assert recovered.running == (claim,)
        retry = await contexts.submit(
            _OWNER, submissions[0], deadline=create_local_deadline(2)
        )
        assert retry == first
        executor = _Executor()
        factory = _ActorFactory(executor)
        completions = _Completions(executor)
        for _ in range(2):
            async with build_native_execution_supervisor(
                contexts, tmp_path, factory, completions, owner=_OWNER
            ) as execution:
                await execution.start(_OWNER)
        assert not factory.activations
        recovered_state = await contexts.snapshot(_OWNER)
        assert (
            recovered_state.operations.require(OperationId("started-effect")).outcome
            is OperationOutcome.OUTCOME_UNKNOWN
        )
        assert (
            recovered_state.operations.require(OperationId("pending-effect")).outcome
            is OperationOutcome.CANCELLED
        )
        remaining = recovered_state.code_runs
        assert remaining.pending == recovered.pending[1:]
        assert not remaining.running
        (interruption,) = remaining.settled
        assert interruption.claim == claim
        assert interruption.outcome is CodeRunOutcome.INTERRUPTED


@pytest.mark.parametrize("peer_unreachable", [False, True], ids=["generic", "peer"])
async def test_code_transport_loss_settles_effects_before_restart(
    tmp_path: Path,
    peer_unreachable: bool,
) -> None:
    now = OccurredAt(time())
    async with _context(tmp_path) as contexts:

        async def execute(
            submission: CodeRunSubmission, claim: CodeRunClaim
        ) -> CodeRunSettlement:
            assert submission.code_run_id == claim.code_run_id
            await _record_unsettled_code_effects(contexts, claim, now)
            if peer_unreachable:
                raise SandboxCrashError(
                    "private sandbox diagnostic"
                ) from ZMQPeerUnreachable(
                    "private routing identity", "private transport diagnostic"
                )
            raise ConnectionError("Lost sandbox transport")

        executor = _Executor()
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _ActorFactory(executor),
            _Completions(executor),
            owner=_OWNER,
            execute_code=execute,
        ) as execution:
            subscription = contexts.subscribe(_OWNER)
            try:
                await execution.start(_OWNER)
                await submit_model_code(
                    contexts,
                    context_id=_OWNER,
                    inference_id=OperationId("lost-transport"),
                    goal_revision=0,
                    completion=ModelCompletion(
                        finish_reason="tool_calls",
                        usage=UsageMetrics(),
                        tool_calls=(
                            ModelToolCall(
                                name="code",
                                call_id="lost",
                                arguments={"code": "42"},
                            ),
                        ),
                    ),
                    occurred_at=now,
                    admission_deadline=create_local_deadline(2),
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while True:
                        current = await contexts.snapshot(_OWNER)
                        if current.code_runs.settled:
                            break
                        await subscription.receive()
            finally:
                await subscription.aclose()
            (settlement,) = current.code_runs.settled
            assert settlement.outcome is CodeRunOutcome.INTERRUPTED
            assert settlement.namespace_commit is None
            reason, separator, code = settlement.detail.partition(". Its code was:\n")
            assert separator and code == "42"
            assert "CodeRun" in reason
            if peer_unreachable:
                assert "sandbox" in reason and "unreachable" in reason
                assert "private" not in settlement.detail
            else:
                assert "process stopped" in reason
                assert "unreachable" not in reason
            assert (
                current.operations.require(OperationId("started-effect")).outcome
                is OperationOutcome.OUTCOME_UNKNOWN
            )
            assert (
                current.operations.require(OperationId("pending-effect")).outcome
                is OperationOutcome.CANCELLED
            )


async def test_code_runs_of_one_context_run_concurrently_beside_its_run_loop(
    tmp_path: Path,
) -> None:
    entered = anyio.Event()
    release = anyio.Event()
    claims: list[CodeRunClaim] = []

    async def execute(
        submission: CodeRunSubmission, claim: CodeRunClaim
    ) -> CodeRunSettlement:
        claims.append(claim)
        if submission.canonical_code.strip() == "1":
            entered.set()
            await release.wait()
        return CodeRunSettlement(claim=claim, outcome=CodeRunOutcome.SUCCEEDED)

    async with _context(tmp_path) as contexts:
        worker = _Executor()
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _ActorFactory(worker),
            _Completions(worker),
            owner=_OWNER,
            execute_code=execute,
        ) as execution:
            await execution.start(_OWNER)
            accepted = []
            for value in (1, 2):
                now = OccurredAt(time())
                completion = ModelCompletion(
                    usage=UsageMetrics(),
                    finish_reason="tool_calls",
                    tool_calls=(
                        ModelToolCall(
                            call_id="provider-call",
                            name="code",
                            arguments={"code": f"{value}"},
                        ),
                    ),
                )
                submission = partial(
                    submit_model_code,
                    contexts,
                    context_id=_OWNER,
                    inference_id=OperationId(f"inference-{value}"),
                    goal_revision=0,
                    completion=completion,
                    occurred_at=now,
                )
                receipt = await submission(admission_deadline=create_local_deadline(2))
                retry = await submission(admission_deadline=create_local_deadline(2))
                assert retry == receipt
                accepted.append(receipt.code_run_id)
            assert accepted[0] != accepted[1]
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
            await _admit(contexts)
            await _wait_for_run_phase(contexts, RunId("run"), RunPhase.SUCCEEDED)
            subscription = contexts.subscribe(_OWNER)
            try:
                # The second CodeRun settles while the first still runs.
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while True:
                        queue = (await contexts.current(_OWNER)).code_runs
                        if queue.settled:
                            break
                        await subscription.receive()
                (second,) = queue.settled
                assert second.claim.code_run_id == accepted[1]
                assert tuple(claim.code_run_id for claim in queue.running) == (
                    accepted[0],
                )
                release.set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while True:
                        queue = (await contexts.current(_OWNER)).code_runs
                        if len(queue.settled) == 2:
                            break
                        await subscription.receive()
            finally:
                await subscription.aclose()
            assert {item.claim for item in queue.settled} == set(claims)
            assert not queue.pending
            assert not queue.running


@pytest.mark.parametrize("revise_goal", [False, True])
async def test_code_judgment_is_a_durable_context_input(
    tmp_path: Path, revise_goal: bool
) -> None:
    now = OccurredAt(time())
    command = Command(
        command_id=CommandId("submit-judgment"),
        name=SUBMIT_CODE_RUN,
        data=SubmitCodeRun(
            message_id=MessageId("submitted-judgment"),
            occurred_at=now,
            source=_SOURCE,
            submission=CodeRunSubmission(
                code_run_id=CodeRunId("judgment"),
                context_id=_OWNER,
                canonical_code="raise NeedsDecision('Pick a revision')",
                inputs=CodeRuntimePreparation(args=encoded_python_value({})),
            ),
        ),
    )

    async def execute(
        submission: CodeRunSubmission, claim: CodeRunClaim
    ) -> CodeRunSettlement:
        assert submission.code_run_id == claim.code_run_id
        return CodeRunSettlement(
            claim=claim,
            outcome=CodeRunOutcome.NEEDS_DECISION,
            decision=CodeDecisionRequest(reason="Pick a revision"),
        )

    async with native_external_runs(tmp_path) as opened:
        contexts = opened.contexts
        worker = _Executor()
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _ActorFactory(worker),
            _Completions(worker),
            owner=_OWNER,
            execute_code=execute,
        ) as execution:
            await execution.start(_OWNER)
            subscription = contexts.subscribe(_OWNER)
            try:
                await contexts.submit(
                    _OWNER, command, deadline=create_local_deadline(2)
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while True:
                        state = await contexts.current(_OWNER)
                        if state.code_runs.settled:
                            break
                        await subscription.receive()
            finally:
                await subscription.aclose()

    async with native_external_runs(tmp_path, recover=True) as opened:
        contexts = opened.contexts
        await contexts.submit(_OWNER, command, deadline=create_local_deadline(2))
        state = await contexts.snapshot(_OWNER)
        definitions = contexts.artifacts_for(_OWNER).message_definitions
        items = pending_context_event_origins(state, definitions)
        assert len(items) == 1
        frame = state.inbox.frame(items[0].message_id)
        assert frame.meta.name == CODE_RUN_SETTLED
        assert len(state.code_runs.settled) == 1

        if revise_goal:
            await contexts.submit(
                _OWNER,
                Command(
                    command_id=CommandId("revise-before-code-judgment"),
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=_OWNER,
                        expected_revision=state.record.revision,
                        instructions="A different goal",
                        message_id=MessageId("code-judgment-goal-revised"),
                        occurred_at=OccurredAt(time()),
                        source=_SOURCE,
                    ),
                ),
                deadline=create_local_deadline(2),
            )
        for _ in range(2):
            await opened.conversation.dispatch_pending_context_conversation(_OWNER)
        admitted = await contexts.snapshot(_OWNER)
        judgment_wakes = tuple(
            run
            for run in admitted.runs
            if run.invocation.wake_message_id == frame.meta.id
        )
        assert len(judgment_wakes) == (0 if revise_goal else 1)
        assert admitted.code_runs.settled == state.code_runs.settled
        assert all(
            item.message_id != frame.meta.id
            for item in pending_context_event_origins(admitted, definitions)
        )


@pytest.mark.parametrize(
    ("ended", "detail", "cause"),
    [
        (CodeRunOutcome.SUCCEEDED, "", CODE_RUN_GOAL_CHANGED),
        (CodeRunOutcome.FAILED, "The call was refused", CODE_RUN_GOAL_CHANGED),
        (CodeRunOutcome.CANCELLED, "", CODE_RUN_GOAL_CHANGED),
        (CodeRunOutcome.CANCELLED, CODE_RUN_GOAL_CHANGED, CODE_RUN_GOAL_CHANGED),
        (CodeRunOutcome.CANCELLED, "Stopped by a person", "Stopped by a person"),
    ],
    ids=["finished", "refused", "stopped", "cancelled", "cancelled-before"],
)
async def test_code_that_settles_after_a_goal_revision_names_the_revision(
    tmp_path: Path, ended: CodeRunOutcome, detail: str, cause: str
) -> None:
    """The code may end by its refused call or by the Host's cancellation."""

    now = OccurredAt(time())
    claim = CodeRunClaim(
        code_run_id=CodeRunId("superseded"),
        claim_id=MessageId("claim-superseded"),
        context_id=_OWNER,
    )

    def transition(name: CommandName, data: RecordCodeRunTransition) -> Command:
        return Command(command_id=CommandId(str(name)), name=name, data=data)

    async with _context(tmp_path) as contexts:
        state = await contexts.current(_OWNER)
        for command in (
            transition(
                SUBMIT_CODE_RUN,
                SubmitCodeRun(
                    message_id=MessageId("submit-superseded"),
                    occurred_at=now,
                    source=_SOURCE,
                    submission=CodeRunSubmission(
                        code_run_id=claim.code_run_id,
                        context_id=_OWNER,
                        canonical_code="42",
                        inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                    ),
                ),
            ),
            transition(
                CLAIM_CODE_RUN,
                ClaimCodeRun(
                    message_id=claim.claim_id,
                    occurred_at=now,
                    source=_SOURCE,
                    claim=claim,
                ),
            ),
            Command(
                command_id=CommandId("revise-running-code-goal"),
                name=CHANGE_CONTEXT_METADATA,
                data=ChangeContextMetadata(
                    context_id=_OWNER,
                    expected_revision=state.record.revision,
                    instructions="A different goal",
                    message_id=MessageId("running-code-goal-revised"),
                    occurred_at=now,
                    source=_SOURCE,
                ),
            ),
            transition(
                SETTLE_CODE_RUN,
                SettleCodeRun(
                    message_id=MessageId("settle-superseded"),
                    occurred_at=now,
                    source=_SOURCE,
                    settlement=CodeRunSettlement(
                        claim=claim, outcome=ended, detail=detail
                    ),
                ),
            ),
        ):
            await contexts.submit(_OWNER, command, deadline=create_local_deadline(2))
        (settled,) = (await contexts.current(_OWNER)).code_runs.settled
    assert (settled.outcome, settled.detail) == (CodeRunOutcome.CANCELLED, cause)


async def test_an_event_whose_process_cannot_start_still_tells_the_model_its_code(
    tmp_path: Path,
) -> None:
    code = "raise NeedsDecision('Summarize the mail')"

    @asynccontextmanager
    async def refuse(
        submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[CallbackCodeRuns]:
        del submission, file_policy
        raise OSError("No process can start")
        yield  # pragma: no cover

    async with _context(tmp_path) as contexts:
        await contexts.submit(
            _OWNER,
            Command(
                command_id=CommandId("submit-event-code"),
                name=SUBMIT_CODE_RUN,
                data=SubmitCodeRun(
                    message_id=MessageId("event-code-submitted"),
                    occurred_at=_now(),
                    source=_SOURCE,
                    submission=CodeRunSubmission(
                        code_run_id=CodeRunId("event-code"),
                        context_id=_OWNER,
                        canonical_code=code,
                        inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                    ),
                ),
            ),
            deadline=create_local_deadline(2),
        )
        worker = _Executor()
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _ActorFactory(worker),
            _Completions(worker),
            owner=_OWNER,
            code_runtime_factory=refuse,
        ) as supervisor:
            subscription = contexts.subscribe(_OWNER)
            try:
                await supervisor.start(_OWNER)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not (await contexts.current(_OWNER)).code_runs.settled:
                        await subscription.receive()
            finally:
                await subscription.aclose()
        (settlement,) = (await contexts.current(_OWNER)).code_runs.settled
    assert settlement.outcome is CodeRunOutcome.INTERRUPTED
    assert settlement.wakes
    assert code in settlement.detail


@pytest.mark.parametrize("revise_during_startup", [False, True])
async def test_code_queued_for_a_revised_goal_is_cancelled_before_python(
    tmp_path: Path,
    revise_during_startup: bool,
) -> None:
    invoked: list[CodeRunClaim] = []

    async def execute(
        submission: CodeRunSubmission, claim: CodeRunClaim
    ) -> CodeRunSettlement:
        invoked.append(claim)
        return CodeRunSettlement(claim=claim, outcome=CodeRunOutcome.SUCCEEDED)

    opened: list[ContextId] = []

    async def revise(contexts: ContextSupervisor) -> None:
        state = await contexts.current(_OWNER)
        await contexts.submit(
            _OWNER,
            Command(
                command_id=CommandId("revise-queued-code-goal"),
                name=CHANGE_CONTEXT_METADATA,
                data=ChangeContextMetadata(
                    context_id=_OWNER,
                    expected_revision=state.record.revision,
                    instructions="A different goal",
                    message_id=MessageId("queued-code-goal-revised"),
                    occurred_at=_now(),
                    source=_SOURCE,
                ),
            ),
            deadline=create_local_deadline(2),
        )

    async with _context(tmp_path) as contexts:
        now = OccurredAt(time())
        state = await contexts.current(_OWNER)
        receipt = await submit_model_code(
            contexts,
            context_id=_OWNER,
            inference_id=OperationId("pre-revision-inference"),
            goal_revision=state.code_runs.goal_revision.value,
            completion=ModelCompletion(
                finish_reason="tool_calls",
                usage=UsageMetrics(),
                tool_calls=(
                    ModelToolCall(
                        call_id="old-call", name="code", arguments={"code": "42"}
                    ),
                ),
            ),
            occurred_at=now,
            admission_deadline=create_local_deadline(2),
        )
        if not revise_during_startup:
            await revise(contexts)
    async with _context(tmp_path) as contexts:
        reopened = await contexts.current(_OWNER)
        assert reopened.code_runs.goal_revision.value == int(not revise_during_startup)

        @asynccontextmanager
        async def open_runtime(
            submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
        ):
            assert file_policy.context_id == submission.context_id
            opened.append(submission.context_id)
            if revise_during_startup:
                await revise(contexts)
            yield CallbackCodeRuns(execute)

        worker = _Executor()
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _ActorFactory(worker),
            _Completions(worker),
            owner=_OWNER,
            code_runtime_factory=open_runtime,
        ) as supervisor:
            subscription = contexts.subscribe(_OWNER)
            try:
                await supervisor.start(_OWNER)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while True:
                        current = await contexts.current(_OWNER)
                        if current.code_runs.settled:
                            break
                        await subscription.receive()
            finally:
                await subscription.aclose()
    assert opened == ([_OWNER] if revise_during_startup else [])
    assert not invoked
    (settlement,) = current.code_runs.settled
    assert settlement.claim.code_run_id == receipt.code_run_id
    assert settlement.outcome is CodeRunOutcome.CANCELLED


async def _complete_delegated(
    opened: NativeExternalRuns,
    workspace: ContextId,
    work_item_id: WorkItemId,
    value: str,
) -> None:
    """Complete a delegated WorkItem with its result, as its owner's code would."""

    await opened.commands.submit(
        workspace,
        Command(
            command_id=CommandId(f"complete-{work_item_id}"),
            name=COMPLETE_WORK,
            data=CompleteWorkItem(
                work_item_id=work_item_id,
                returned=WorkReturn(value=value),
                message_id=MessageId(f"completed-{work_item_id}"),
                occurred_at=_now(),
            ),
        ),
        deadline=create_local_deadline(2),
    )


_FIRST_ANCHOR, _SECOND_ANCHOR = (
    MessageId("request-invoices"),
    MessageId("request-receipts"),
)


async def _delegate_two_requests(
    opened: NativeExternalRuns, tmp_path: Path
) -> tuple[ContextId, ContextId, dict[MessageId, WorkItemId]]:
    """Let Personal delegate two requests of the person to two Workspaces."""

    async def create_workspace(opened: NativeExternalRuns, key: str) -> ContextId:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": key},
            json={
                "instructions": key,
                "spec": {"model_id": "model", "mcp_servers": []},
            },
        )
        assert response.status_code == 200, response.text
        return ContextCreated.model_validate_json(response.content).context_id

    first = await create_workspace(opened, "route-invoices")
    second = await create_workspace(opened, "route-receipts")
    routes = {
        _FIRST_ANCHOR: (first, "Check invoices"),
        _SECOND_ANCHOR: (second, "Check receipts"),
    }
    delegated: dict[MessageId, WorkItemId] = {}

    async def route_inference(
        state: ContextState, run: RunRecord, origin: ContextInferenceOrigin
    ) -> None:
        if origin.input_message_id not in routes:
            await record_inference_end(
                opened.commands,
                context_id=_OWNER,
                inference_id=origin.operation_id,
                goal_revision=state.code_runs.goal_revision.value,
                completion=ModelCompletion(finish_reason="stop", usage=UsageMetrics()),
                occurred_at=_now(),
                admission_deadline=create_local_deadline(2),
                inference_origin=origin,
            )
            return
        await submit_model_code(
            opened.commands,
            context_id=_OWNER,
            inference_id=run.invocation.operation_id,
            goal_revision=state.code_runs.goal_revision.value,
            inference_origin=origin,
            completion=ModelCompletion(
                finish_reason="tool_calls",
                usage=UsageMetrics(),
                tool_calls=(
                    ModelToolCall(
                        name="code",
                        call_id=f"route-{origin.input_message_id}",
                        arguments={"code": "return None"},
                    ),
                ),
            ),
            occurred_at=_now(),
            admission_deadline=create_local_deadline(2),
        )

    async def route_code(
        submission: CodeRunSubmission, claim: CodeRunClaim
    ) -> CodeRunSettlement:
        assert submission.inference_origin is not None
        anchor = submission.inference_origin.input_message_id
        workspace, task = routes[anchor]
        item = await _delegate_from_code(
            opened.contexts,
            opened.conversation,
            claim,
            f"delegate-{anchor}",
            ContextDelegateRequest(context_id=workspace, task=task),
        )
        delegated[anchor] = item.work_item_id
        return CodeRunSettlement(claim=claim, outcome=CodeRunOutcome.SUCCEEDED)

    worker = _Executor()
    async with build_native_execution_supervisor(
        opened.contexts,
        tmp_path,
        _ActorFactory(worker),
        _Completions(worker),
        owner=_OWNER,
        execute_code=route_code,
        execute_inference=route_inference,
    ) as supervisor:
        subscription = opened.contexts.subscribe(_OWNER)
        try:
            await supervisor.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                for count, anchor in enumerate(routes, start=1):
                    await opened.commands.submit(
                        _OWNER,
                        Command(
                            command_id=CommandId(f"post-{anchor}"),
                            name=POST_MESSAGE,
                            data=PostCommunicationMessage(
                                channel_id=operator_channel_id(_OWNER),
                                sender_endpoint_id=dashboard_endpoint_id(_OWNER),
                                content=TextMessageContent(
                                    kind=MessageContentKind.TEXT, text=str(anchor)
                                ),
                                attachments=(),
                                message_id=anchor,
                                occurred_at=_now(),
                                reply_to=None,
                                origin=None,
                            ),
                        ),
                        deadline=create_local_deadline(2),
                    )
                    while len(delegated) < count:
                        await opened.conversation.dispatch_pending_context_conversation(
                            _OWNER
                        )
                        await subscription.receive()
                # Personal reads both outcomes and goes idle.
                while True:
                    await opened.conversation.dispatch_pending_context_conversation(
                        _OWNER
                    )
                    current = await opened.contexts.current(_OWNER)
                    if len(current.code_runs.settled) == len(routes) and not any(
                        run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED}
                        for run in current.runs
                    ):
                        break
                    await subscription.receive()
        finally:
            await subscription.aclose()
    return first, second, delegated


async def test_two_delegations_reach_their_own_requests_across_restart(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        first, second, delegated = await _delegate_two_requests(opened, tmp_path)
        for anchor, (workspace, task) in {
            _FIRST_ANCHOR: (first, "Check invoices"),
            _SECOND_ANCHOR: (second, "Check receipts"),
        }.items():
            received = await opened.contexts.current(workspace)
            item = received.work.require(delegated[anchor])
            assert (item.goal, item.phase) == (task, WorkPhase.ACTIVE)
        # The later request finishes first; its result reaches its own request.
        await _complete_delegated(
            opened, second, delegated[_SECOND_ANCHOR], "Receipts are ready"
        )
        await opened.conversation.dispatch_pending_context_conversation(second)
        # The earlier one finishes while nothing forwards it, then the Host stops.
        await _complete_delegated(
            opened, first, delegated[_FIRST_ANCHOR], "Invoices are ready"
        )

    async with native_external_runs(tmp_path, recover=True) as reopened:
        for workspace in (first, second, first, second):
            await reopened.conversation.dispatch_pending_context_conversation(workspace)
        personal = await reopened.contexts.current(_OWNER)
        receipts = tuple(
            item.reply_to
            for item in personal.communication.messages
            if item.sender_endpoint_id == context_endpoint_id(_OWNER)
        )
        assert sorted(receipts) == sorted((_FIRST_ANCHOR, _SECOND_ANCHOR))
        assert {
            record.anchor_message_id: record.outcome is not None
            and record.outcome.phase is WorkPhase.COMPLETED
            for record in personal.delegations
        } == {_FIRST_ANCHOR: True, _SECOND_ANCHOR: True}


async def _post_from_person(
    opened: NativeExternalRuns, message_id: MessageId, reply_to: MessageId | None
) -> None:
    await opened.commands.submit(
        _OWNER,
        Command(
            command_id=CommandId(f"post-{message_id}"),
            name=POST_MESSAGE,
            data=PostCommunicationMessage(
                channel_id=operator_channel_id(_OWNER),
                sender_endpoint_id=dashboard_endpoint_id(_OWNER),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text=f"About {reply_to}"
                ),
                attachments=(),
                message_id=message_id,
                occurred_at=_now(),
                reply_to=reply_to,
                origin=None,
            ),
        ),
        deadline=create_local_deadline(2),
    )


async def test_a_follow_up_under_a_delegated_request_reaches_its_workspace(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        first, second, delegated = await _delegate_two_requests(opened, tmp_path)
        runs_before = len((await opened.contexts.current(_OWNER)).runs)
        follow_up = MessageId("follow-up-invoices")
        await _post_from_person(opened, follow_up, _FIRST_ANCHOR)
        await opened.conversation.dispatch_pending_context_conversation(_OWNER)

        personal = await opened.contexts.current(_OWNER)
        assert len(personal.runs) == runs_before
        (pending,) = (
            item
            for item in personal.conversation_inputs
            if item.source_message_id == follow_up
        )
        assert pending.claimed and pending.assigned_run_id is None
        workspace = await opened.contexts.current(first)
        (routed,) = (
            item
            for item in workspace.conversation_inputs
            if item.source_message_id == follow_up
        )
        copy = workspace.communication.posted_message(routed.source_message_id)
        item = workspace.work.require(delegated[_FIRST_ANCHOR])
        assert item.delegation is not None
        assert copy.reply_to == item.delegation.request_message_id
        receipt = await opened.contexts.get_message(first, routed.message_id)
        assert receipt is not None
        assert isinstance(receipt[2].data, ContextMessageReceived)
        routing = receipt[2].data.routing
        assert routing is not None
        assert (
            routing.source_context_id,
            routing.target_context_id,
            routing.basis,
            routing.delegation_id,
        ) == (
            _OWNER,
            first,
            DeliveryBasis.REPLY_CHAIN,
            item.delegation.delegation_id,
        )
        assert not any(
            received.source_message_id == follow_up
            for received in (await opened.contexts.current(second)).conversation_inputs
        )

        # The Workspace's answer shows under the person's follow-up.
        answer = MessageId("answer-follow-up")
        await opened.commands.submit(
            first,
            Command(
                command_id=CommandId("answer-follow-up"),
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=parent_context_channel_id(first, _OWNER),
                    sender_endpoint_id=context_endpoint_id(first),
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="Found 3 invoices"
                    ),
                    attachments=(),
                    message_id=answer,
                    occurred_at=_now(),
                    reply_to=follow_up,
                    origin=None,
                ),
            ),
            deadline=create_local_deadline(2),
        )
        await opened.conversation.dispatch_pending_context_conversation(first)
        personal = await opened.contexts.current(_OWNER)
        assert [
            message.content.text
            for message in personal.communication.messages
            if message.reply_to == follow_up
            and isinstance(message.content, TextMessageContent)
        ] == ["Found 3 invoices"]
        assert len(personal.runs) == runs_before


async def test_a_follow_up_under_a_request_nobody_delegated_wakes_personal(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        await _delegate_two_requests(opened, tmp_path)
        runs_before = len((await opened.contexts.current(_OWNER)).runs)
        unrelated = MessageId("request-unrelated")
        await _post_from_person(opened, unrelated, None)
        follow_up = MessageId("follow-up-unrelated")
        await _post_from_person(opened, follow_up, unrelated)
        await opened.conversation.dispatch_pending_context_conversation(_OWNER)
        personal = await opened.contexts.current(_OWNER)
        (pending,) = (
            item
            for item in personal.conversation_inputs
            if item.source_message_id == follow_up
        )
        assert not pending.claimed
        assert len(personal.runs) > runs_before
