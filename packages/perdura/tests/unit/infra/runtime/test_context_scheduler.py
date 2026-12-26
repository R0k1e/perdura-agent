"""Native execution uses real Context Actor transactions and Python Actor residency."""

import errno
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.context_definitions import context_message_registry, no_effective_skills
from helpers.context_directory import acknowledge_context_ready, admit_context_intent
from helpers.context_execution import responsible_descriptor
from helpers.damaged_rows import damaged_rows
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.native_run_execution import (
    CallbackCodeRuns,
    NativeExecutionConfigurationChecks,
    SimpleCodeExecutor,
    build_native_scheduler,
)
from helpers.python_values import encoded_python_value
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    FIRE_EVENT_TIMER,
    RECORD_EXTERNAL_EVENT_FIRE,
    REGISTER_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    FileChangeKind,
    FileEventSource,
    FileEventValue,
    FireEventTimer,
    FireOrdinal,
    RecordExternalEventFire,
    RegisterEventSubscription,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_submission import submit_model_code
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.inbox import scheduler
from perdura.infra.inbox.scheduler import (
    ContextLanes,
    ExecuteCodeRun,
    SettleCodeRunCallback,
)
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
from perdura.infra.telemetry.runtime_diagnostics import (
    BindableRuntimeDiagnosticSink,
)
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.context.code_run_definitions import (
    CANCEL_CODE_RUN,
    CLAIM_CODE_RUN,
    SETTLE_CODE_RUN,
    SUBMIT_CODE_RUN,
    CancelCodeRun,
    ClaimCodeRun,
    CodeRunCancelRequested,
    RecordCodeRunTransition,
    SettleCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_GOAL_CHANGED,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    ContextInferenceOrigin,
    InferenceExecution,
    InferencePhase,
)
from perdura.kernel.context.command_table import context_commands
from perdura.kernel.context.commands import ADMIT_INFERENCE, AdmitInference
from perdura.kernel.context.conversation import InferenceInvocation
from perdura.kernel.context.events.models import derive_event_schedule_id
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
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
from perdura.kernel.context.namespace_rows import namespace_lineage
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.open_code import open_code_runs
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_SETTLEMENT,
    EVENT_ACTION,
    EVENT_OCCURRENCE,
    INFERENCE,
    OPERATION,
)
from perdura.kernel.context.workspace_grants import (
    GRANT_WORKSPACE,
    REVOKE_WORKSPACE_GRANT,
    GrantWorkspace,
    RevokeWorkspaceGrant,
)
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    NamespaceCodeRunOwner,
    NamespaceGenerationCommit,
    NamespaceGenerationManifest,
    NamespaceGenerationRef,
    NamespacePayloadChecksum,
    dump_namespace,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.sandbox_errors import SandboxUnreachable
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import StoredKind
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallQueued,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from pydantic import BaseModel

_OWNER = ContextId("personal")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


@asynccontextmanager
async def _context(
    tmp_path: Path,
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
        artifacts=ContextActorArtifacts(
            commands=context_commands(
                skill_is_effective=no_effective_skills,
                bytes_match=lambda _context, _record: True,
            ),
            message_definitions=context_message_registry(),
            require_packages=lambda _rows: None,
        ),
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


class _UnexpectedInference:
    def __init__(self) -> None:
        self.calls: list[ContextInferenceOrigin] = []

    async def __call__(
        self, _context_id: ContextId, execution: InferenceExecution
    ) -> None:
        self.calls.append(execution.admission.origin)
        raise AssertionError("This Context must not run an inference")


def _now() -> OccurredAt:
    return OccurredAt(time())


@dataclass(frozen=True)
class _Code:
    """The CodeRuns of the Context: submitted, running and settled."""

    pending: tuple[CodeRunSubmission, ...]
    running: tuple[CodeRunClaim, ...]
    settled: tuple[CodeRunSettlement, ...]


async def _code(contexts: ContextSupervisor) -> _Code:
    return await contexts.read(
        _OWNER,
        lambda rows: _Code(
            pending=open_code_runs(rows),
            running=rows.all(CODE_RUN_CLAIM),
            settled=rows.all(CODE_RUN_SETTLEMENT),
        ),
    )


async def _settled(contexts: ContextSupervisor, count: int = 1) -> _Code:
    """The CodeRuns once this many have settled."""

    subscription = contexts.subscribe(_OWNER)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while len((code := await _code(contexts)).settled) < count:
                await subscription.receive()
            return code
    finally:
        await subscription.aclose()


async def _claimed(contexts: ContextSupervisor, code_run_id: CodeRunId) -> None:
    """Return once this CodeRun was claimed."""

    subscription = contexts.subscribe(_OWNER)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while all(
                claim.code_run_id != code_run_id
                for claim in (await _code(contexts)).running
            ):
                await subscription.receive()
    finally:
        await subscription.aclose()


async def _phase(
    contexts: ContextSupervisor, inference_id: OperationId
) -> InferencePhase:
    admission = await contexts.read(
        _OWNER, lambda rows: rows.get(INFERENCE, str(inference_id))
    )
    assert admission is not None
    assert admission.lifecycle is not None
    return admission.lifecycle.phase


async def _outcome(contexts: ContextSupervisor, identity: str) -> OperationOutcome:
    operation = await contexts.read(_OWNER, lambda rows: rows.get(OPERATION, identity))
    assert operation is not None
    assert operation.outcome is not None
    return operation.outcome


async def _admit_inference(
    contexts: ContextSupervisor, identity: str = "inference"
) -> OperationId:
    """Admit one native Inference the Context's opening wakes, as the Host does."""

    state = await contexts.now(_OWNER)
    lineage = ContextLineage(nodes=(state.record,))
    await contexts.submit(
        _OWNER,
        Command(
            command_id=CommandId(f"admit-{identity}"),
            name=ADMIT_INFERENCE,
            data=AdmitInference(
                invocation=InferenceInvocation(
                    context_id=_OWNER,
                    operation_id=OperationId(identity),
                    wake_message_id=state.record.opened_message_id,
                ),
                lineage=lineage,
                configuration=resolve_context(lineage),
                responsible=responsible_descriptor(_OWNER),
                message_id=MessageId(f"admitted-{identity}"),
                occurred_at=_now(),
                source=_SOURCE,
            ),
        ),
        deadline=create_local_deadline(2),
    )
    return OperationId(identity)


async def _cancel_inference(
    contexts: ContextSupervisor, inference_id: OperationId
) -> None:
    await contexts.submit(
        _OWNER,
        Command(
            command_id=CommandId(f"cancel-{inference_id}"),
            name=TERMINATE_INFERENCE,
            data=TerminateInference(
                context_id=_OWNER,
                inference_id=inference_id,
                phase=InferencePhase.CANCELLED,
                message_id=MessageId(f"cancelled-{inference_id}"),
                occurred_at=_now(),
                source=_SOURCE,
            ),
        ),
        deadline=create_local_deadline(2),
    )


async def _wait_for_inference_phase(
    contexts: ContextSupervisor, inference_id: OperationId, phase: InferencePhase
) -> None:
    subscription = contexts.subscribe(_OWNER)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while await _phase(contexts, inference_id) is not phase:
                await subscription.receive()
    finally:
        await subscription.aclose()


async def _request_close(contexts: ContextSupervisor) -> None:
    state = await contexts.now(_OWNER)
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
async def test_closing_context_does_not_execute_or_fail_its_queued_inference(tmp_path):
    async with _context(tmp_path) as contexts:
        inference = await _admit_inference(contexts)
        await _request_close(contexts)
        unexpected = _UnexpectedInference()
        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            execute_inference=unexpected,
        ) as execution:
            await execution.start(_OWNER)
            await anyio.wait_all_tasks_blocked()
            pending = await contexts.now(_OWNER)
            assert await _phase(contexts, inference) is InferencePhase.QUEUED
            assert pending.record.lifecycle is ContextLifecycle.CLOSING
            await _cancel_inference(contexts, inference)
            await _wait_for_inference_phase(
                contexts, inference, InferencePhase.CANCELLED
            )
        assert not unexpected.calls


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

    async def infer(_context_id: ContextId, execution: InferenceExecution) -> None:
        started.set()
        await release.wait()
        with anyio.CancelScope(shield=True):
            exit_started.set()
            await allow_exit.wait()
            owner_exited.set()

    async with _context(tmp_path) as contexts:
        inference = await _admit_inference(contexts)
        async with build_native_scheduler(
            contexts, tmp_path, owner=_OWNER, execute_inference=infer
        ) as execution:
            try:
                await execution.start(_OWNER)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await started.wait()
                if closing:
                    await _request_close(contexts)
                await _cancel_inference(contexts, inference)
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
                state = await contexts.now(_OWNER)
                assert state.record.lifecycle is (
                    ContextLifecycle.CLOSING if closing else ContextLifecycle.OPEN
                )
                assert await _phase(contexts, inference) is InferencePhase.CANCELLED
            finally:
                allow_exit.set()


@pytest.mark.anyio
async def test_closing_context_allows_active_cancellation_and_cleanup(tmp_path):
    started = anyio.Event()
    release = anyio.Event()
    finished = anyio.Event()

    async def infer(_context_id: ContextId, execution: InferenceExecution) -> None:
        started.set()
        try:
            await release.wait()
        finally:
            finished.set()

    async with _context(tmp_path) as contexts:
        inference = await _admit_inference(contexts)
        async with build_native_scheduler(
            contexts, tmp_path, owner=_OWNER, execute_inference=infer
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await started.wait()
            await _request_close(contexts)
            await _cancel_inference(contexts, inference)
            release.set()
            await _wait_for_inference_phase(
                contexts, inference, InferencePhase.CANCELLED
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await finished.wait()
        closing = await contexts.now(_OWNER)
        assert closing.record.lifecycle is ContextLifecycle.CLOSING


@pytest.mark.anyio
async def test_empty_context_scope_starts_once_and_stops_without_runtime(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        unexpected = _UnexpectedInference()
        async with build_native_scheduler(
            contexts, tmp_path, owner=_OWNER, execute_inference=unexpected
        ) as execution:
            await execution.start(_OWNER)
            await execution.start(_OWNER)
            await execution.stop(_OWNER)
        assert not unexpected.calls
        assert (await contexts.now(_OWNER)).record.title == "Personal"


@pytest.mark.anyio
async def test_a_queued_cancel_settles_without_running_its_inference(
    tmp_path: Path,
) -> None:
    async with _context(tmp_path) as contexts:
        inference = await _admit_inference(contexts)
        await _cancel_inference(contexts, inference)
        unexpected = _UnexpectedInference()
        async with build_native_scheduler(
            contexts, tmp_path, owner=_OWNER, execute_inference=unexpected
        ) as execution:
            await execution.start(_OWNER)
            await anyio.wait_all_tasks_blocked()
        assert await _phase(contexts, inference) is InferencePhase.CANCELLED
        # A native Inference is not a Run: nothing is reported as one.
        assert not unexpected.calls


def _write_generation(
    store: FilesystemNamespaceGenerationStore, claim_id: MessageId, terminal: MessageId
) -> NamespaceGenerationRef:
    payload = dump_namespace({"terminal": str(terminal)})
    return store.write_generation(
        _OWNER,
        NamespaceCodeRunOwner(claim_id=claim_id),
        NamespaceGenerationManifest(
            step_terminal_message_id=terminal,
            committed_command_id=CommandId(f"{terminal}:settle"),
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


async def _run_code_that_commits_a_namespace(
    contexts: ContextSupervisor,
    store: FilesystemNamespaceGenerationStore,
    identity: str,
) -> NamespaceGenerationRef:
    code_run_id, settled = CodeRunId(identity), MessageId(f"{identity}-settled")
    claim = CodeRunClaim(
        code_run_id=code_run_id,
        context_id=_OWNER,
        claim_id=MessageId(f"{identity}-claimed"),
    )
    reference = _write_generation(store, claim.claim_id, settled)
    lineage = await contexts.read(_OWNER, lambda rows: namespace_lineage(rows, 1))
    predecessor = lineage[0] if lineage else None
    for name, data in (
        (
            SUBMIT_CODE_RUN,
            SubmitCodeRun(
                submission=CodeRunSubmission(
                    code_run_id=code_run_id,
                    context_id=_OWNER,
                    canonical_code="pass",
                    inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                ),
                message_id=MessageId(f"{identity}-submitted"),
                occurred_at=_now(),
                source=_SOURCE,
            ),
        ),
        (
            CLAIM_CODE_RUN,
            ClaimCodeRun(
                claim=claim,
                message_id=claim.claim_id,
                occurred_at=_now(),
                source=_SOURCE,
            ),
        ),
        (
            SETTLE_CODE_RUN,
            SettleCodeRun(
                settlement=CodeRunSettlement(
                    claim=claim,
                    outcome=CodeRunOutcome.SUCCEEDED,
                    namespace_commit=NamespaceGenerationCommit(
                        generation=reference, predecessor=predecessor
                    ),
                ),
                message_id=settled,
                occurred_at=_now(),
                source=_SOURCE,
            ),
        ),
    ):
        await contexts.submit(
            _OWNER,
            Command(command_id=CommandId(f"{identity}:{name}"), name=name, data=data),
            deadline=create_local_deadline(2),
        )
    return reference


@pytest.mark.anyio
@pytest.mark.parametrize("keep", [1, 3])
async def test_a_context_keeps_the_newest_generations_its_code_committed(
    tmp_path: Path, keep: int
) -> None:
    async with _context(tmp_path) as contexts:
        store = FilesystemNamespaceGenerationStore(tmp_path)
        references = [
            await _run_code_that_commits_a_namespace(contexts, store, f"code-{index}")
            for index in range(5)
        ]
        orphan = _write_generation(
            store, MessageId("lost-claim"), MessageId("uncommitted-orphan")
        )
        before = await contexts.now(_OWNER)
        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            generation_keep=keep,
        ) as execution:
            await execution.start(_OWNER)
            await execution.stop(_OWNER)
        # Nothing was committed: the Context is still at the same position.
        assert await contexts.now(_OWNER) == before
        # The lineage's newest `keep` survive: the head where it was published,
        # the rest in the Context's cache entry.
        head, demoted = references[-1], references[-keep:-1]
        for reference in (*references, orphan):
            terminal = reference.step_terminal_message_id
            published = namespace_generation_dir(tmp_path, _OWNER, terminal)
            waiting = demoted_namespace_generation_dir(tmp_path, _OWNER, terminal)
            assert published.is_dir() is (reference == head)
            assert waiting.is_dir() is (reference in demoted)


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
    """A loop that fails after it started is stated, replaced, and serves its work."""

    crashes = 0
    run_loop = ContextLanes.run

    async def crash_once(
        self: ContextLanes, *, task_status=anyio.TASK_STATUS_IGNORED
    ) -> None:
        nonlocal crashes
        if crashes == 0:
            crashes += 1
            task_status.started()
            await anyio.lowlevel.checkpoint()
            raise RuntimeError("execution loop defect")
        return await run_loop(self, task_status=task_status)

    monkeypatch.setattr(ContextLanes, "run", crash_once)
    async with _context(tmp_path) as contexts:
        inference = await _admit_inference(contexts)
        diagnostics = _Diagnostics()
        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            diagnostics=diagnostics,
            restart_policy=ObserverRestartPolicy(
                attempts=2, first_delay_seconds=0.01, stable_seconds=300.0
            ),
        ) as execution:
            await execution.start(_OWNER)
            await _wait_for_inference_phase(
                contexts, inference, InferencePhase.SUCCEEDED
            )
        (diagnostic,) = diagnostics.published
        assert diagnostic.code is RuntimeDiagnosticCode.CONTEXT_EXECUTION_FAILED
        assert diagnostic.context_id == _OWNER


@pytest.mark.anyio
async def test_an_execution_loop_failing_past_the_bound_is_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the restart bound the Context's execution stays unavailable and says so."""

    async def always_crash(
        self: ContextLanes, *, task_status=anyio.TASK_STATUS_IGNORED
    ) -> None:
        task_status.started()
        await anyio.lowlevel.checkpoint()
        raise RuntimeError("execution loop defect")

    monkeypatch.setattr(ContextLanes, "run", always_crash)
    async with _context(tmp_path) as contexts:
        diagnostics = _Diagnostics()
        async with build_native_scheduler(
            contexts,
            tmp_path,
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
async def test_an_execution_loop_that_lacks_a_resource_is_replaced_until_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk does not count towards the bound, and is stated once."""

    monkeypatch.setattr(scheduler, "TRY_AGAIN_SECONDS", 0.01)
    refusals = 0
    run_loop = ContextLanes.run

    async def refused_often(
        self: ContextLanes, *, task_status=anyio.TASK_STATUS_IGNORED
    ) -> None:
        nonlocal refusals
        if refusals < 5:
            refusals += 1
            task_status.started()
            await anyio.lowlevel.checkpoint()
            raise OSError(errno.ENOSPC, "No space left on device")
        return await run_loop(self, task_status=task_status)

    monkeypatch.setattr(ContextLanes, "run", refused_often)
    async with _context(tmp_path) as contexts:
        inference = await _admit_inference(contexts)
        diagnostics = _Diagnostics()
        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            diagnostics=diagnostics,
            restart_policy=ObserverRestartPolicy(
                attempts=1, first_delay_seconds=0.01, stable_seconds=300.0
            ),
        ) as execution:
            await execution.start(_OWNER)
            await _wait_for_inference_phase(
                contexts, inference, InferencePhase.SUCCEEDED
            )
        assert refusals == 5
        assert len(diagnostics.published) == 1


async def _record_unsettled_code_effects(
    contexts: ContextSupervisor, claim: CodeRunClaim, now: OccurredAt
) -> None:
    for identity in ("started-effect", "pending-effect"):
        await contexts.submit(
            _OWNER,
            Command(
                command_id=CommandId(f"request-{identity}"),
                name=RECORD_OPERATION,
                data=RecordOperation(
                    operation_id=OperationId(identity),
                    occurred_at=now,
                    request=RecordSyscallRequest(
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
            ),
            deadline=create_local_deadline(2),
        )
    await contexts.submit(
        _OWNER,
        Command(
            command_id=CommandId("started-effect"),
            name=RECORD_OPERATION,
            data=RecordOperation(
                operation_id=OperationId("started-effect"),
                occurred_at=now,
                started=RecordSyscallExecutionStarted(
                    operation_id=OperationId("started-effect"),
                    message_id=MessageId("started-effect"),
                    occurred_at=now,
                ),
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
        recovered = await _code(contexts)
        assert recovered.pending == tuple(
            item.model_copy(update={"submitted_at": now}) for item in pending
        )
        assert recovered.running == (claim,)
        retry = await contexts.submit(
            _OWNER, submissions[0], deadline=create_local_deadline(2)
        )
        assert retry == first
        unexpected = _UnexpectedInference()
        for _ in range(2):
            async with build_native_scheduler(
                contexts,
                tmp_path,
                owner=_OWNER,
                execute_inference=unexpected,
            ) as execution:
                await execution.start(_OWNER)
        assert not unexpected.calls
        assert (
            await _outcome(contexts, "started-effect")
            is OperationOutcome.OUTCOME_UNKNOWN
        )
        assert await _outcome(contexts, "pending-effect") is OperationOutcome.CANCELLED
        remaining = await _code(contexts)
        assert remaining.pending == recovered.pending[1:]
        assert not remaining.running
        (interruption,) = remaining.settled
        assert interruption.claim == claim
        assert interruption.outcome is CodeRunOutcome.INTERRUPTED


async def test_work_a_lost_host_left_in_a_queue_ends_at_the_next_start(
    tmp_path: Path,
) -> None:
    """Its code gave a Handle and ended; no process holds the queue any more."""

    now = OccurredAt(time())
    claim = CodeRunClaim(
        code_run_id=CodeRunId("queues"),
        context_id=_OWNER,
        claim_id=MessageId("claim-queues"),
    )
    queued = OperationId("queued-call")
    steps: tuple[tuple[CommandName, BaseModel], ...] = (
        (
            SUBMIT_CODE_RUN,
            SubmitCodeRun(
                message_id=MessageId("submitted-queues"),
                occurred_at=now,
                source=_SOURCE,
                submission=CodeRunSubmission(
                    context_id=_OWNER,
                    code_run_id=claim.code_run_id,
                    canonical_code="call = server.call('slow')",
                    inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                    notify=CodeRunNotify.NEVER,
                ),
            ),
        ),
        (
            CLAIM_CODE_RUN,
            ClaimCodeRun(
                message_id=claim.claim_id, occurred_at=now, source=_SOURCE, claim=claim
            ),
        ),
        (
            RECORD_OPERATION,
            RecordOperation(
                operation_id=queued,
                occurred_at=now,
                request=RecordSyscallRequest(
                    operation_id=queued,
                    context_id=_OWNER,
                    run_id=None,
                    origin=CodeRunOperationOrigin(claim_message_id=claim.claim_id),
                    request=SyscallRequest(
                        name=SyscallName("mcp.call"),
                        arguments={},
                        result_authority=MessageAuthority.RUNTIME,
                    ),
                    message_id=MessageId("requested-queued"),
                    occurred_at=now,
                    deadline_at=None,
                    host_handle_source_operation_id=None,
                ),
                queued=RecordSyscallQueued(
                    operation_id=queued,
                    message_id=MessageId("queued-queued"),
                    limit_seconds=600,
                ),
            ),
        ),
        (
            SETTLE_CODE_RUN,
            SettleCodeRun(
                settlement=CodeRunSettlement(
                    claim=claim, outcome=CodeRunOutcome.SUCCEEDED
                ),
                awaited=False,
                message_id=MessageId("settled-queues"),
                occurred_at=now,
                source=_SOURCE,
            ),
        ),
    )
    async with _context(tmp_path) as contexts:
        for number, (name, data) in enumerate(steps):
            await contexts.submit(
                _OWNER,
                Command(command_id=CommandId(f"queues-{number}"), name=name, data=data),
                deadline=create_local_deadline(2),
            )

    async with _context(tmp_path) as contexts:
        async with build_native_scheduler(
            contexts, tmp_path, owner=_OWNER, execute_inference=_UnexpectedInference()
        ) as execution:
            await execution.start(_OWNER)
        assert await _outcome(contexts, str(queued)) is OperationOutcome.CANCELLED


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
                raise SandboxUnreachable("private sandbox diagnostic")
            raise ConnectionError("Lost sandbox transport")

        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            execute_code=execute,
        ) as execution:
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
            (settlement,) = (await _settled(contexts)).settled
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
                await _outcome(contexts, "started-effect")
                is OperationOutcome.OUTCOME_UNKNOWN
            )
            assert (
                await _outcome(contexts, "pending-effect") is OperationOutcome.CANCELLED
            )


class _MortalProcesses:
    """Resident processes whose CodeRuns end with the first process.

    Its CodeRuns stay listed after their settlement committed until the test
    lets them leave.
    """

    def __init__(self, dying: int) -> None:
        self._dying = dying
        self.ran: list[tuple[int, CodeRunId]] = []
        self.open_processes: list[int] = []
        self.opened = 0
        self.all_dying_run = anyio.Event()
        self.die = anyio.Event()
        self.leave = anyio.Event()
        self.following_arrived = anyio.Event()
        self.start_replacement = anyio.Event()

    @asynccontextmanager
    async def open(
        self, submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[CallbackCodeRuns]:
        del submission, file_policy
        process = self.opened
        self.opened += 1
        if process:
            self.following_arrived.set()
            await self.start_replacement.wait()

        async def execute(
            submission: CodeRunSubmission, claim: CodeRunClaim
        ) -> CodeRunSettlement:
            self.ran.append((process, submission.code_run_id))
            if process:
                return CodeRunSettlement(claim=claim, outcome=CodeRunOutcome.SUCCEEDED)
            if self.die.is_set():
                self.following_arrived.set()
            if len(self.ran) == self._dying:
                self.all_dying_run.set()
            await self.die.wait()
            runs.accepts_code = False
            return CodeRunSettlement(
                claim=claim, outcome=CodeRunOutcome.INTERRUPTED, detail="It died."
            )

        runs = _LeavingCodeRuns(execute, self.leave)
        self.open_processes.append(process)
        try:
            yield runs
        finally:
            self.open_processes.remove(process)


class _LeavingCodeRuns(CallbackCodeRuns):
    """Holds each interrupted CodeRun after its settlement committed."""

    def __init__(self, execute: SimpleCodeExecutor, leave: anyio.Event) -> None:
        super().__init__(execute)
        self._leave = leave

    async def __call__(
        self,
        submission: CodeRunSubmission,
        claim: CodeRunClaim,
        settle: SettleCodeRunCallback,
    ) -> CodeRunSettlement:
        settlement = await super().__call__(submission, claim, settle)
        if settlement.outcome is CodeRunOutcome.INTERRUPTED:
            await self._leave.wait()
        return settlement


@pytest.mark.parametrize("dying", [1, 2])
async def test_code_submitted_before_dead_code_left_gets_a_fresh_process(
    tmp_path: Path, dying: int
) -> None:
    """The settlement is committed, its CodeRun is still listed: no reuse."""

    processes = _MortalProcesses(dying)
    async with _context(tmp_path) as contexts:

        async def submit(name: str) -> CodeRunId:
            receipt = await submit_model_code(
                contexts,
                context_id=_OWNER,
                inference_id=OperationId(f"inference-{name}"),
                goal_revision=0,
                completion=ModelCompletion(
                    usage=UsageMetrics(),
                    finish_reason="tool_calls",
                    tool_calls=(
                        ModelToolCall(
                            call_id=name, name="code", arguments={"code": "42"}
                        ),
                    ),
                ),
                occurred_at=_now(),
                admission_deadline=create_local_deadline(2),
            )
            return receipt.code_run_id

        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            code_runtime_factory=processes.open,
        ) as execution:
            await execution.start(_OWNER)
            dead = [await submit(f"dying-{index}") for index in range(dying)]
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await processes.all_dying_run.wait()
            processes.die.set()
            await _settled(contexts, dying)

            following = await submit("following")
            await _claimed(contexts, following)
            processes.leave.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await processes.following_arrived.wait()
            # The dead process is closed before another one starts.
            assert processes.open_processes == []

            # Code submitted while the replacement starts joins it.
            beside = await submit("beside")
            processes.start_replacement.set()
            queue = await _settled(contexts, dying + 2)

        outcomes = {item.claim.code_run_id: item.outcome for item in queue.settled}
        assert outcomes == {
            **dict.fromkeys(dead, CodeRunOutcome.INTERRUPTED),
            following: CodeRunOutcome.SUCCEEDED,
            beside: CodeRunOutcome.SUCCEEDED,
        }
        # Nothing the dead process held ran a second time.
        assert processes.ran == [
            *((0, code_run_id) for code_run_id in dead),
            (1, following),
            (1, beside),
        ]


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
        async with build_native_scheduler(
            contexts,
            tmp_path,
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
            inference = await _admit_inference(contexts)
            await _wait_for_inference_phase(
                contexts, inference, InferencePhase.SUCCEEDED
            )
            # The second CodeRun settles while the first still runs.
            queue = await _settled(contexts)
            (second,) = queue.settled
            assert second.claim.code_run_id == accepted[1]
            assert tuple(claim.code_run_id for claim in queue.running) == (accepted[0],)
            release.set()
            queue = await _settled(contexts, 2)
            assert {item.claim for item in queue.settled} == set(claims)
            assert not queue.pending
            assert not queue.running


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
        state = await contexts.now(_OWNER)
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
        (settled,) = (await _code(contexts)).settled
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
        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            code_runtime_factory=refuse,
        ) as supervisor:
            await supervisor.start(_OWNER)
            (settlement,) = (await _settled(contexts)).settled
    assert settlement.outcome is CodeRunOutcome.INTERRUPTED
    assert settlement.wakes
    assert code in settlement.detail


async def test_an_interrupted_action_names_the_event_it_was_for(tmp_path: Path) -> None:
    """Two firings of one timer and a changed file, each cut off, stay apart."""

    @asynccontextmanager
    async def refuse(
        submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[CallbackCodeRuns]:
        del submission, file_policy
        raise OSError("No process can start")
        yield  # pragma: no cover

    action = EventFunctionAction(
        name="handle", code="async def handle(event):\n    print(event)"
    )
    timer, watch = SubscriptionId("every-minute"), SubscriptionId("reports")
    watched = prepared_host_watch_source(tmp_path)
    sources = {
        timer: (TimerEverySource(seconds=60, max_fires=2), None),
        watch: (FileEventSource(paths=("*.txt",)), watched),
    }
    begun = float(_now()) - 600
    commands: list[tuple[CommandName, BaseModel]] = [
        (
            REGISTER_EVENT_SUBSCRIPTION,
            RegisterEventSubscription(
                subscription=EventSubscription(
                    subscription_id=subscription_id,
                    owner_context_id=_OWNER,
                    source=source,
                    filesystem_source=filesystem_source,
                    action=action,
                    origin=EventSubscriptionOrigin.AGENT,
                ),
                event_message_id=MessageId(f"{subscription_id}:registered"),
                occurred_at=OccurredAt(begun),
            ),
        )
        for subscription_id, (source, filesystem_source) in sources.items()
    ]
    commands += [
        (
            FIRE_EVENT_TIMER,
            FireEventTimer(
                schedule_id=derive_event_schedule_id(timer, FireOrdinal(ordinal)),
                fired_at=OccurredAt(begun + 60 * ordinal),
                event_message_id=MessageId(f"fired-{ordinal}"),
            ),
        )
        for ordinal in (1, 2)
    ]
    commands.append(
        (
            RECORD_EXTERNAL_EVENT_FIRE,
            RecordExternalEventFire(
                subscription_id=watch,
                source=FileEventValue(
                    path="report-1021.txt",
                    change=FileChangeKind.CREATED,
                    occurred_at=OccurredAt(begun + 200),
                ),
                event_message_id=MessageId("fired-file"),
                occurred_at=OccurredAt(begun + 200),
            ),
        )
    )
    async with _context(tmp_path) as contexts:
        for number, (name, data) in enumerate(commands):
            await contexts.submit(
                _OWNER,
                Command(command_id=CommandId(f"event-{number}"), name=name, data=data),
                deadline=create_local_deadline(2),
            )
        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            code_runtime_factory=refuse,
        ) as supervisor:
            await supervisor.start(_OWNER)
            settled = (await _settled(contexts, 3)).settled
    assert {item.outcome for item in settled} == {CodeRunOutcome.INTERRUPTED}
    told = [
        json.loads(
            item.detail.split(". Its event was: ", 1)[1].split(". Its code", 1)[0]
        )
        for item in settled
    ]
    assert sorted(item["fire_ordinal"] for item in told if "fire_ordinal" in item) == [
        1,
        2,
    ]
    assert [item["path"] for item in told if "path" in item] == ["report-1021.txt"]
    assert all("async def handle" in item.detail for item in settled)


async def test_code_a_person_cancelled_before_it_began_ends_cancelled_at_the_stop(
    tmp_path: Path,
) -> None:
    """The stop finds its process still opening; the cancel came first."""

    opening = anyio.Event()

    @asynccontextmanager
    async def never_opens(
        _submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[ExecuteCodeRun]:
        assert file_policy.context_id == _OWNER
        opening.set()
        await anyio.sleep_forever()
        yield CallbackCodeRuns(_never_runs)

    async with _context(tmp_path) as contexts:
        await _submit_code(contexts, "1")
        (submission,) = (await _code(contexts)).pending
        async with build_native_scheduler(
            contexts, tmp_path, owner=_OWNER, code_runtime_factory=never_opens
        ) as execution:
            await execution.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await opening.wait()
            await contexts.submit(
                _OWNER,
                Command(
                    command_id=CommandId("cancel-opening"),
                    name=CANCEL_CODE_RUN,
                    data=CancelCodeRun(
                        message_id=MessageId("cancel-opening"),
                        occurred_at=_now(),
                        source=_SOURCE,
                        cancellation=CodeRunCancelRequested(
                            context_id=_OWNER,
                            code_run_id=submission.code_run_id,
                            reason="Not needed any more",
                        ),
                    ),
                ),
                deadline=create_local_deadline(2),
            )
        (settlement,) = (await _settled(contexts)).settled
    assert settlement.outcome is CodeRunOutcome.CANCELLED
    assert settlement.detail.startswith("Not needed any more")
    assert not settlement.stopped_by_host


async def test_a_stop_while_code_is_claimed_leaves_no_claim_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop comes after the claim is stored and before the lanes hear of it."""

    stored = anyio.Event()
    heard = anyio.Event()

    @asynccontextmanager
    async def opens(
        _submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[ExecuteCodeRun]:
        assert file_policy.context_id == _OWNER
        yield CallbackCodeRuns(_never_runs)

    async with _context(tmp_path) as contexts, anyio.create_task_group() as after:
        await _submit_code(contexts, "1")
        submit = contexts.submit

        async def answers_late(
            context_id: ContextId, command: Command, *, deadline: LocalDeadline
        ) -> AppendReceipt:
            receipt = await submit(context_id, command, deadline=deadline)
            if command.name == CLAIM_CODE_RUN:
                stored.set()
                await heard.wait()
            return receipt

        monkeypatch.setattr(contexts, "submit", answers_late)

        async def host() -> None:
            async with build_native_scheduler(
                contexts, tmp_path, owner=_OWNER, code_runtime_factory=opens
            ) as execution:
                await execution.start(_OWNER)
                await anyio.sleep_forever()

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as running:
                running.start_soon(host)
                await stored.wait()
                running.cancel_scope.cancel()
                # The claim is answered only once the stop has reached its lanes.
                after.start_soon(_set_when_the_others_wait, heard)
        code = await _code(contexts)
    assert not code.running
    (settlement,) = code.settled
    assert settlement.outcome is CodeRunOutcome.INTERRUPTED
    assert settlement.detail.startswith("The Agent stopped before this code started")


async def _set_when_the_others_wait(event: anyio.Event) -> None:
    await anyio.wait_all_tasks_blocked()
    event.set()


async def _never_runs(
    _submission: CodeRunSubmission, claim: CodeRunClaim
) -> CodeRunSettlement:
    raise AssertionError(f"This code must not run: {claim.code_run_id}")


@pytest.mark.anyio
@pytest.mark.parametrize("damaged_kind", [EVENT_ACTION, EVENT_OCCURRENCE])
async def test_a_refused_pause_lets_the_other_firings_run_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damaged_kind: StoredKind[BaseModel]
) -> None:
    """The trigger with the damaged row ends between its read and its pause."""

    ran: list[CodeRunSubmission] = []

    async def execute(
        submission: CodeRunSubmission, claim: CodeRunClaim
    ) -> CodeRunSettlement:
        ran.append(submission)
        return CodeRunSettlement(claim=claim, outcome=CodeRunOutcome.SUCCEEDED)

    door, bell = SubscriptionId("door"), SubscriptionId("bell")
    begun = float(_now()) - 600
    commands: list[tuple[CommandName, BaseModel]] = []
    for name in (door, bell):
        commands += [
            (
                REGISTER_EVENT_SUBSCRIPTION,
                RegisterEventSubscription(
                    subscription=EventSubscription(
                        subscription_id=name,
                        owner_context_id=_OWNER,
                        source=TimerEverySource(seconds=60, max_fires=1),
                        filesystem_source=None,
                        action=EventFunctionAction(
                            name="look", code=f"async def look(event):\n    {name}\n"
                        ),
                        origin=EventSubscriptionOrigin.AGENT,
                    ),
                    event_message_id=MessageId(f"{name}:registered"),
                    occurred_at=OccurredAt(begun),
                ),
            ),
            (
                FIRE_EVENT_TIMER,
                FireEventTimer(
                    schedule_id=derive_event_schedule_id(name, FireOrdinal(1)),
                    fired_at=OccurredAt(begun + 60),
                    event_message_id=MessageId(f"{name}:fired"),
                ),
            ),
        ]
    async with _context(tmp_path) as contexts:
        for number, (name, data) in enumerate(commands):
            await contexts.submit(
                _OWNER,
                Command(command_id=CommandId(f"event-{number}"), name=name, data=data),
                deadline=create_local_deadline(2),
            )
        submit = contexts.submit
        pauses: list[CommandId] = []

        async def ended_first(
            context_id: ContextId, command: Command, *, deadline: LocalDeadline
        ) -> AppendReceipt:
            if (
                isinstance(command.data, SubmitCodeRun)
                and command.data.submission.unreadable is not None
            ):
                if not pauses:
                    await submit(
                        _OWNER,
                        Command(
                            command_id=CommandId("end-the-door"),
                            name=CANCEL_EVENT_SUBSCRIPTION,
                            data=CancelEventSubscription(
                                subscription_id=door,
                                event_message_id=MessageId("door:ended"),
                                occurred_at=_now(),
                            ),
                        ),
                        deadline=create_local_deadline(2),
                    )
                pauses.append(command.command_id)
            return await submit(context_id, command, deadline=deadline)

        monkeypatch.setattr(contexts, "submit", ended_first)
        (key,) = await contexts.read(
            _OWNER,
            lambda rows: [
                damaged_kind.key(row)
                for row in rows.all(damaged_kind)
                if "door" in row.model_dump_json()
            ],
        )
        async with damaged_rows(tmp_path, str(_OWNER), damaged_kind.name, keys=(key,)):
            async with build_native_scheduler(
                contexts, tmp_path, owner=_OWNER, execute_code=execute
            ) as supervisor:
                await supervisor.start(_OWNER)
                await _settled(contexts)
                # The lane rests: a later commit finds it without another pause.
                asked = len(pauses)
                await _wait_for_inference_phase(
                    contexts, await _admit_inference(contexts), InferencePhase.SUCCEEDED
                )
    assert [submission.subscription_id for submission in ran] == [bell]
    # One pause was asked for, with the retries of a single Command.
    assert len(set(pauses)) == 1
    assert len(pauses) == asked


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
        state = await contexts.now(_OWNER)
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
        goal = await contexts.read(_OWNER, goal_revision)
        receipt = await submit_model_code(
            contexts,
            context_id=_OWNER,
            inference_id=OperationId("pre-revision-inference"),
            goal_revision=goal,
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
        assert await contexts.read(_OWNER, goal_revision) == int(
            not revise_during_startup
        )

        @asynccontextmanager
        async def open_runtime(
            submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
        ):
            assert file_policy.context_id == submission.context_id
            opened.append(submission.context_id)
            if revise_during_startup:
                await revise(contexts)
            yield CallbackCodeRuns(execute)

        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            code_runtime_factory=open_runtime,
        ) as supervisor:
            await supervisor.start(_OWNER)
            current = await _settled(contexts)
    assert opened == ([_OWNER] if revise_during_startup else [])
    assert not invoked
    (settlement,) = current.settled
    assert settlement.claim.code_run_id == receipt.code_run_id
    assert settlement.outcome is CodeRunOutcome.CANCELLED


_TAKEN_BACK = AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="files.example:443")


class _LateReads(NativeExecutionConfigurationChecks):
    """Reads of the current authority that wait while the test holds them."""

    def __init__(self, contexts: ContextSupervisor) -> None:
        super().__init__(contexts, _OWNER)
        self.open = anyio.Event()
        self.open.set()
        self.unavailable = False

    async def runtime_file_authority(
        self, context_id: ContextId
    ) -> tuple[ContextNow, CurrentFilePolicy]:
        await self.open.wait()
        if self.unavailable:
            raise ContextRuntimeUnavailableError(context_id)
        return await super().runtime_file_authority(context_id)


async def _give(contexts: ContextSupervisor) -> None:
    """A person allows an address for the task."""

    await contexts.submit(
        _OWNER,
        Command(
            command_id=CommandId("give"),
            name=GRANT_WORKSPACE,
            data=GrantWorkspace(
                context_id=_OWNER,
                goal_epoch=0,
                entries=(_TAKEN_BACK,),
                request_message_id=MessageId("card"),
                message_id=MessageId("given"),
                occurred_at=_now(),
                source=_SOURCE,
            ),
        ),
        deadline=create_local_deadline(2),
    )


async def _take_back(contexts: ContextSupervisor) -> None:
    await contexts.submit(
        _OWNER,
        Command(
            command_id=CommandId("take-back"),
            name=REVOKE_WORKSPACE_GRANT,
            data=RevokeWorkspaceGrant(
                context_id=_OWNER,
                entry=_TAKEN_BACK,
                message_id=MessageId("taken-back"),
                occurred_at=_now(),
                source=_SOURCE,
            ),
        ),
        deadline=create_local_deadline(2),
    )


async def _submit_code(contexts: ContextSupervisor, code: str) -> None:
    await submit_model_code(
        contexts,
        context_id=_OWNER,
        inference_id=OperationId("inference"),
        goal_revision=0,
        completion=ModelCompletion(
            usage=UsageMetrics(),
            finish_reason="tool_calls",
            tool_calls=(
                ModelToolCall(
                    call_id="provider-call", name="code", arguments={"code": code}
                ),
            ),
        ),
        occurred_at=_now(),
        admission_deadline=create_local_deadline(2),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("idle", [False, True], ids=["running", "idle"])
async def test_a_grant_given_and_taken_back_unseen_still_ends_what_it_allowed(
    tmp_path: Path, idle: bool
) -> None:
    """The lanes read the authority once, after both commits.

    It is the authority they knew before, but the process could have opened
    something in between.
    """

    async def give_and_take_back(
        contexts: ContextSupervisor, reads: _LateReads
    ) -> None:
        reads.open = anyio.Event()
        await _give(contexts)
        await _take_back(contexts)
        reads.open.set()

    ended = await _ended_while(tmp_path, idle=idle, happens=give_and_take_back)
    assert idle or "authority changed" in ended


@pytest.mark.anyio
async def test_code_whose_authority_cannot_be_read_is_told_so(tmp_path: Path) -> None:
    async def cannot_be_read(contexts: ContextSupervisor, reads: _LateReads) -> None:
        reads.unavailable = True
        await _give(contexts)

    ended = await _ended_while(tmp_path, idle=False, happens=cannot_be_read)
    assert ended == "The Context execution authority became unavailable"


async def _ended_while(
    tmp_path: Path,
    *,
    idle: bool,
    happens: Callable[[ContextSupervisor, _LateReads], Awaitable[None]],
) -> str:
    """What code that waits, or its idle process, was ended with."""

    entered, release, closed = anyio.Event(), anyio.Event(), anyio.Event()

    class _Cancelled(CallbackCodeRuns):
        async def cancel(self, claim: CodeRunClaim) -> bool:
            release.set()
            return await super().cancel(claim)

    async def execute(
        submission: CodeRunSubmission, claim: CodeRunClaim
    ) -> CodeRunSettlement:
        entered.set()
        if not idle:
            await release.wait()
        return CodeRunSettlement(
            claim=claim,
            outcome=CodeRunOutcome.CANCELLED
            if release.is_set()
            else CodeRunOutcome.SUCCEEDED,
        )

    @asynccontextmanager
    async def process(
        first_submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[ExecuteCodeRun]:
        try:
            yield _Cancelled(execute)
        finally:
            closed.set()

    async with _context(tmp_path) as contexts:
        reads = _LateReads(contexts)
        async with build_native_scheduler(
            contexts,
            tmp_path,
            owner=_OWNER,
            configurations=reads,
            code_runtime_factory=process,
        ) as execution:
            await execution.start(_OWNER)
            await _submit_code(contexts, "1")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
            if idle:
                await _settled(contexts)
            await anyio.wait_all_tasks_blocked()
            assert not closed.is_set()

            await happens(contexts, reads)

            if idle:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await closed.wait()
                return ""
            (ended,) = (await _settled(contexts)).settled
            assert ended.outcome is CodeRunOutcome.CANCELLED
            return ended.detail
