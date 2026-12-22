"""Native execution uses real Context Actor transactions and Python Actor residency."""

from collections.abc import AsyncIterator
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
from helpers.historical_step_commands import (
    START_RUN,
    START_STEP,
    RunOpeningFacts,
    StartRun,
    StartStep,
    historical_context_command_definitions,
    opening_brief_message_ids,
)
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import (
    CallbackCodeRuns,
    build_native_execution_supervisor,
)
from helpers.python_values import encoded_python_value, python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import (
    ContextDelegateRequest,
    ContextHostOperation,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    SyscallName,
    SyscallRequest,
)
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
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_submission import record_inference_end, submit_model_code
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.contracts.public.context_creation import ContextCreated
from perdura.infra.runtime.context_execution import ContextRunLoop
from perdura.infra.runtime.context_observer_supervisor import (
    ObserverRestartPolicy,
)
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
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
from perdura.kernel.config import ExecutionConfig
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
from perdura.kernel.context.definitions import (
    ADMIT_RUN,
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.execution_input import pending_context_event_origins
from perdura.kernel.context.file_permissions import CurrentFilePolicy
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
from perdura.kernel.context.work.commands import COMPLETE_WORK
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase, WorkReturn
from perdura.kernel.execution.execution_identity import (
    derive_step_exit_command_id,
    derive_step_terminal_message_id,
)
from perdura.kernel.execution.models import (
    CancellationMode,
    ErrorCategory,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    NamespaceGenerationManifest,
    NamespaceGenerationRef,
    NamespacePayloadChecksum,
    dump_namespace,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.sandbox_errors import SandboxCrashError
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
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.commands import (
    CancelRun,
    RecordStepExit,
    RunContinue,
    RunFail,
    RunReturn,
    RunWait,
)
from perdura.kernel.run.definitions import CANCEL_RUN, RECORD_STEP_EXIT
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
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
    def __init__(self, *, historical: bool = False) -> None:
        self.historical = historical

    async def build(self) -> ContextActorArtifacts:
        registry = MessageDefinitionRegistry()
        for definition in context_message_definitions():
            registry.register(definition)
        registry.close()
        definitions, installer = compose_effective_message_definition_registry(registry)
        commands = CommandDefinitionRegistry()
        command_definitions = (
            historical_context_command_definitions
            if self.historical
            else context_command_definitions
        )
        for definition in command_definitions(
            # Steps these cases record are identical filler; the no-progress
            # limit is not what they are about.
            ExecutionConfig(
                runtime_operation_timeout_seconds=5,
                max_code_runs_without_progress=1_000,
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
async def _context(
    tmp_path: Path, *, historical: bool = False
) -> AsyncIterator[ContextSupervisor]:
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
        artifacts=Artifacts(historical=historical),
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


class _Completions:
    def __init__(self) -> None:
        self.runs: list[RunRecord] = []
        self.observed = anyio.Event()

    async def __call__(self, run: RunRecord) -> None:
        self.runs.append(run)
        self.observed.set()


class _UnexpectedInference:
    def __init__(self) -> None:
        self.calls: list[ContextInferenceOrigin] = []

    async def __call__(
        self, state: ContextState, run: RunRecord, origin: ContextInferenceOrigin
    ) -> None:
        self.calls.append(origin)
        raise AssertionError("This Context must not run an inference")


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
                    wake_message_id=(
                        state.record.opened_message_id
                        if recovery_of is None
                        else state.run(recovery_of).transition_message_id
                    ),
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
        unexpected = _UnexpectedInference()
        completions = _Completions()
        async with build_native_execution_supervisor(
            contexts, tmp_path, completions, owner=_OWNER, execute_inference=unexpected
        ) as execution:
            await execution.start(_OWNER)
            await anyio.wait_all_tasks_blocked()
            pending = await contexts.snapshot(_OWNER)
            assert pending.run(RunId("run")).phase is RunPhase.QUEUED
            assert pending.record.lifecycle is ContextLifecycle.CLOSING
            await _cancel(contexts, CancellationMode.HARD)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        assert not unexpected.calls
        assert completions.runs[0].phase is RunPhase.CANCELLED


@pytest.mark.anyio
@pytest.mark.parametrize("closing", (True, False), ids=("closing", "open"))
async def test_owner_exit_after_cancelled_stop_wakes_only_closing_context(
    tmp_path: Path, closing: bool
) -> None:
    exit_started = anyio.Event()
    allow_exit = anyio.Event()
    owner_exited = anyio.Event()

    started = anyio.Event()
    release = anyio.Event()

    async def infer(
        state: ContextState, run: RunRecord, origin: ContextInferenceOrigin
    ) -> None:
        started.set()
        await release.wait()
        with anyio.CancelScope(shield=True):
            exit_started.set()
            await allow_exit.wait()
            owner_exited.set()

    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        completions = _Completions()
        async with build_native_execution_supervisor(
            contexts, tmp_path, completions, owner=_OWNER, execute_inference=infer
        ) as execution:
            try:
                await execution.start(_OWNER)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await started.wait()
                if closing:
                    await _request_close(contexts)
                await _cancel(contexts, CancellationMode.GRACEFUL)
                release.set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await exit_started.wait()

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
            finally:
                allow_exit.set()


@pytest.mark.anyio
async def test_closing_context_allows_active_cancellation_and_cleanup(tmp_path):
    started = anyio.Event()
    release = anyio.Event()
    finished = anyio.Event()

    async def infer(
        state: ContextState, run: RunRecord, origin: ContextInferenceOrigin
    ) -> None:
        started.set()
        try:
            await release.wait()
        finally:
            finished.set()

    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        completions = _Completions()
        async with build_native_execution_supervisor(
            contexts, tmp_path, completions, owner=_OWNER, execute_inference=infer
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await started.wait()
            await _request_close(contexts)
            await _cancel(contexts, CancellationMode.GRACEFUL)
            release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        state = await contexts.snapshot(_OWNER)
        assert state.record.lifecycle is ContextLifecycle.CLOSING
        assert state.run(RunId("run")).phase is RunPhase.CANCELLED
        assert finished.is_set()


@pytest.mark.anyio
async def test_empty_context_scope_starts_once_and_stops_without_runtime(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        unexpected = _UnexpectedInference()
        completions = _Completions()
        async with build_native_execution_supervisor(
            contexts, tmp_path, completions, owner=_OWNER, execute_inference=unexpected
        ) as execution:
            await execution.start(_OWNER)
            await execution.start(_OWNER)
            await execution.stop(_OWNER)
        assert not unexpected.calls
        assert completions.runs == []
        assert (await contexts.snapshot(_OWNER)).record.title == "Personal"


@pytest.mark.anyio
async def test_queued_cancel_reports_canonical_terminal_without_constructing_runtime(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        await _admit(contexts)
        await _cancel(contexts, CancellationMode.HARD)
        unexpected = _UnexpectedInference()
        completions = _Completions()
        async with build_native_execution_supervisor(
            contexts, tmp_path, completions, owner=_OWNER, execute_inference=unexpected
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await completions.observed.wait()
        canonical = (await contexts.snapshot(_OWNER)).run(RunId("run"))
        assert completions.runs[0] == canonical
        assert canonical.phase is RunPhase.CANCELLED
        assert not unexpected.calls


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
async def test_startup_recovers_interrupted_step_without_executing_history(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path, historical=True) as contexts:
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
                    retained_turn_window=RetainedTurnWindow(
                        mode=RetainedTurnWindowMode.JUMPING, bound=2, ceiling=4, floor=0
                    ),
                    message_id=MessageId("step-started-before-crash"),
                    occurred_at=OccurredAt(time()),
                    source=_SOURCE,
                ),
            ),
            deadline=create_local_deadline(2),
        )
        completions = _Completions()
        async with build_native_execution_supervisor(
            contexts, tmp_path, completions, owner=_OWNER
        ) as execution:
            await execution.start(_OWNER)
            await _wait_for_run_phase(contexts, RunId("run"), RunPhase.FAILED)
            # The application dispatcher admits the replacement. This unit owns
            # its execution and reads the prior Run's committed input.
            await _admit(contexts, "replacement", recovery_of=RunId("run"))
            recovered = await _wait_for_run_phase(
                contexts, RunId("replacement"), RunPhase.SUCCEEDED
            )
        canonical = recovered.run(RunId("run"))
        assert canonical.phase is RunPhase.FAILED
        assert canonical.error is not None
        assert canonical.error.category is ErrorCategory.SANDBOX_FAILED
        replacement = recovered.run(RunId("replacement"))
        assert replacement.system_recovery_restarts == 1
        assert (
            recovered.original_invocation(replacement).input_message_id
            == canonical.invocation.input_message_id
        )
        interrupted = recovered.step(StepId("interrupted")).terminal
        assert interrupted is not None
        assert interrupted.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        assert interrupted.interrupted_before_code
        assert [step.step_id for step in recovered.steps_of(RunId("run"))] == [
            StepId("interrupted")
        ]
        assert not recovered.steps_of(replacement.invocation.run_id)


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
    async with _context(tmp_path, historical=True) as contexts:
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
                        retained_turn_window=RetainedTurnWindow(
                            mode=RetainedTurnWindowMode.JUMPING,
                            bound=2,
                            ceiling=4,
                            floor=0,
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
        unexpected = _UnexpectedInference()
        completions = _Completions()
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            completions,
            owner=_OWNER,
            execute_inference=unexpected,
            generation_keep=keep,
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
        assert not unexpected.calls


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
        completions = _Completions()
        diagnostics = _Diagnostics()
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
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
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _Completions(),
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
        unexpected = _UnexpectedInference()
        completions = _Completions()
        for _ in range(2):
            async with build_native_execution_supervisor(
                contexts,
                tmp_path,
                completions,
                owner=_OWNER,
                execute_inference=unexpected,
            ) as execution:
                await execution.start(_OWNER)
        assert not unexpected.calls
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

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _Completions(),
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
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _Completions(),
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
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _Completions(),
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
        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _Completions(),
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

        async with build_native_execution_supervisor(
            contexts,
            tmp_path,
            _Completions(),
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

    async with build_native_execution_supervisor(
        opened.contexts,
        tmp_path,
        _Completions(),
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
