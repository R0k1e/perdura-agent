"""Context completion reports preserve canonical goal and work evidence."""

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from time import monotonic

import anyio
import pytest
from helpers.context_execution import read_responsible, responsible_descriptor
from helpers.conversation_state import validated_conversation_state
from helpers.mock_provider import execute_python_completion
from helpers.runtime_context import runtime_context
from perdura.abi.context import ContextExecutionStatus, ContextGoalStatus
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_name import RunNameSource
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.abi.plugin.channel import CommunicationOrigin, OperationCommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    CancelEventSubscription,
    EventSubscription,
    EventSubscriptionOrigin,
    FireEventTimer,
    MsgActionSpec,
    RegisterEventSubscription,
    SubscriptionId,
    TimerAtSource,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionDisclosure,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequest,
    PermissionRequiredError,
    PermissionRequirement,
)
from perdura.abi.plugin.provider import UsageMetrics
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    TimeoutBoundaryError,
)
from perdura.app.context_completion import (
    ContextCompletionUseCases,
    goal_family,
    project_context_completion,
)
from perdura.contracts.context_goal import ContextGoalErrorCode
from perdura.kernel.communication.context_opening import (
    opening_communication_facts,
    operator_channel_id,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.events.commands import (
    decide_cancel_event_subscription,
    decide_fire_event_timer,
    decide_register_event_subscription,
)
from perdura.kernel.context.execution_input import carry_pending_input
from perdura.kernel.context.goal import (
    ContextGoalCreator,
    ContextGoalFailed,
    ContextGoalReturned,
    ContextGoalSignature,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.reduced_message import finish_context_message
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.public_value_projection import project_python_value
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.models import RunInvocation, RunNameEntry, RunNameRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    RunId,
    SchemaVersion,
    StepId,
    StepSeq,
)
from returns.result import Failure, Success

CTX = ContextId("opaque-context")
RUN = RunId("opaque-run")
STEP = StepId("opaque-step")
VALUE = PythonValueRef(python_value_id=PythonValueId("a" * 64))


def call():
    return BoundaryCallContext(
        principal_id=PrincipalId("public-caller"),
        source_plane=BoundarySourcePlane.PUBLIC,
        request_id=RequestId("request"),
        trace_context=BoundaryTraceContext(),
        capabilities=frozenset(),
    )


def state(
    *,
    context_id=CTX,
    run_id=RUN,
    creator=None,
    typed=False,
    phase=RunPhase.SUCCEEDED,
    mode=RunInteractionMode.INTERACTIVE,
    summary=None,
    steps=False,
):
    record = ContextRecord(
        context_id=context_id,
        parent_context_id=None
        if context_id == CTX
        else (CTX if creator is None else creator.context_id),
        layer=AgentRole.PERSONAL if context_id == CTX else AgentRole.WORKSPACE,
        goal_signature=ContextGoalSignature(
            creator=creator,
            return_contract=VALUE if typed else None,
            return_contract_excerpt="str" if typed else None,
        ),
        title="Work",
        goal="Goal",
        opened_message_id=MessageId("opened"),
        declarations=ContextDeclarations(
            settings=ExecutionSettings(
                default_model_id="test-model", interaction_mode=mode
            )
        ),
    )
    communication = CommunicationState()
    for message in opening_communication_facts(
        responsible=responsible_descriptor(context_id),
        parent_endpoint=None,
        opening_message_id=MessageId("opened"),
        occurred_at=OccurredAt(0),
        communication=communication,
    ):
        communication = reduce_communication(communication, message)
    initial = ContextState(
        record=record.model_copy(
            update={"responsible_endpoint_id": context_endpoint_id(context_id)}
        ),
        communication=communication,
    )
    invocation = RunInvocation(
        context_id=context_id,
        run_id=run_id,
        operation_id=OperationId(f"invoke-{run_id}"),
    )
    ancestors = ()
    if record.parent_context_id is not None:
        ancestors = (state().record,)
        if record.parent_context_id != CTX:
            ancestors = (*ancestors, state(context_id=record.parent_context_id).record)
    lineage = ContextLineage(nodes=(*ancestors, initial.record))
    admitted = admit_run(
        initial,
        invocation,
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )
    run = admitted.run(run_id).model_copy(
        update={
            "phase": phase,
            "attempt": 1,
            "started_at": OccurredAt(1),
            "settled_at": OccurredAt(5)
            if phase in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED}
            else None,
        }
    )
    projections = ()
    if steps:
        output = StepOutput(value=None)
        execution = StepExecutionRecord(
            runtime_context=runtime_context(
                context_id=context_id, run_id=run_id, step_id=STEP
            ),
            canonical_code="pass",
            intent_summary=summary,
            execution_result=output,
            execution_ms=2000,
            text_output="",
        )
        projection = StepProjection(
            context_id=context_id,
            run_id=run_id,
            step_id=STEP,
            seq=StepSeq(0),
            attempt=1,
            started_message_id=MessageId("step-start"),
            started_at=OccurredAt(1),
            inbox_message_ids=(),
            terminal_message_id=MessageId("step-end"),
            terminal_at=OccurredAt(3),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED, output=output, error=None
            ),
            execution=execution,
        )
        projections = (projection,)
        run = run.model_copy(update={"step_ids": (STEP,)})
    return validated_conversation_state(
        admitted, {"runs": (run,), "steps": projections}
    )


@dataclass
class Subscription:
    runtime: "Runtime"
    receives: int = 0
    closed: bool = False

    async def receive(self):
        self.receives += 1
        self.runtime.current = self.runtime.final
        return LogPosition(self.receives)

    async def aclose(self):
        self.closed = True


@dataclass
class Runtime:
    current: ContextState = field(default_factory=lambda: state(phase=RunPhase.RUNNING))
    final: ContextState = field(default_factory=state)
    extra: tuple[ContextState, ...] = ()
    diagnostics: tuple[RuntimeDiagnosticRecord, ...] = ()
    subscription: Subscription | None = None
    deadline_seconds: float = 10

    @asynccontextmanager
    async def hold(self):
        yield

    async def snapshot(self, context, context_id):
        assert context.principal_id == "public-caller"
        return next(
            item
            for item in (self.current, *self.extra)
            if item.record.context_id == context_id
        )

    async def snapshot_directory(self, context):
        entries = tuple(
            ContextDirectoryEntry(
                intent=ContextProvisioningIntent(
                    context_id=item.record.context_id,
                    parent_context_id=item.record.parent_context_id,
                    layer=item.record.layer,
                    operation_id=OperationId(f"provision-{item.record.context_id}"),
                    goal=item.record.goal,
                    goal_signature=item.record.goal_signature,
                    initial_responsible=read_responsible(item),
                    initial_declarations=item.record.declarations,
                    parent_endpoint=None
                    if item.record.parent_context_id is None
                    else responsible_descriptor(item.record.parent_context_id),
                ),
                provisioning_message_id=MessageId(
                    f"provisioned-{item.record.context_id}"
                ),
                phase=ContextProvisioningPhase.READY,
                opened_message_id=MessageId(f"opened-{item.record.context_id}"),
            )
            for item in (self.current, *self.extra)
        )
        return ContextDirectory(personal_context_id=CTX, entries=entries)

    def subscribe(self, context_id):
        assert context_id == CTX
        self.subscription = Subscription(self)
        return self.subscription

    async def pending_requests(self, context, snapshot):
        return tuple(
            message
            for message in snapshot.communication.messages
            if isinstance(message.content, InteractionRequestContent)
        )

    def definitions(self, context_id):
        registry = MessageDefinitionRegistry()
        for definition in context_message_definitions():
            registry.register(definition)
        registry.close()
        return compose_effective_message_definition_registry(registry)[0]

    def list_records(self, *, context_id):
        return tuple(
            record for record in self.diagnostics if record.context_id == context_id
        )

    def new_deadline(self):
        return LocalDeadline(monotonic() + self.deadline_seconds)


def report(current, *, family=None, diagnostics=()):
    return project_context_completion(
        current,
        family=(current,) if family is None else family,
        diagnostics=diagnostics,
    )


async def observe(runtime, *, wait=False):
    return await ContextCompletionUseCases(
        runtime=runtime, diagnostics=runtime
    ).observe(
        call(),
        CTX,
        wait_for_result=wait,
    )


def settle_goal(current, *, origin=None, projected=True):
    step = current.steps[-1]
    facts = dict(
        message_id=step.terminal_message_id,
        occurred_at=step.terminal_at,
        execution_id=step.run_id,
        step_id=step.step_id,
    )
    if origin is None:
        output = StepOutput(value=VALUE)
        completed = step.model_copy(
            update={
                "terminal": StepTerminal(
                    kind=StepTerminalKind.COMPLETED, output=output, error=None
                ),
                "execution": step.execution.model_copy(
                    update={"execution_result": output}
                ),
            }
        )
        outcome = ContextGoalReturned(
            **facts,
            value=VALUE,
            excerpt="retained excerpt",
            public_projection=project_python_value(
                {"answer": 42}, fallback_excerpt=None
            )
            if projected
            else None,
        )
        steps = (*current.steps[:-1], completed)
    else:
        outcome = ContextGoalFailed(
            **facts,
            origin=origin,
            error=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Goal failed"),
                agent_sentence="Goal failed",
                exit_code=1,
            ),
        )
        steps = current.steps
    return validated_conversation_state(
        current,
        {
            "record": current.record.model_copy(update={"goal_outcome": outcome}),
            "steps": steps,
        },
    )


def operation(*, ctx=CTX, run=RUN, usage=None, arguments=None, index=0):
    completion = execute_python_completion("Recorded", "pass", usage=usage)
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        context_id=ctx,
        run_id=run,
        operation_id=OperationId(f"operation-{index}"),
        origin=StepOperationOrigin(step_id=STEP),
        request=SyscallRequest(
            name=SyscallName("model.infer" if arguments is None else "file.write"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={} if arguments is None else arguments,
        ),
        request_message_id=MessageId(f"requested-{index}"),
        requested_at=OccurredAt(1),
        deadline_at=OccurredAt(30),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"terminal-{index}"),
        terminal_at=OccurredAt(2 + index),
        result=SyscallResult(
            value=completion.model_dump(mode="json") if arguments is None else {}
        ),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("wait", [False, True])
async def test_stopped_untyped_work_reports_idle_with_a_pending_goal(wait):
    runtime = Runtime(current=state())
    result = await observe(runtime, wait=wait)
    assert isinstance(result, Success), result
    completion = result.unwrap()
    assert completion.context_id == CTX
    assert completion.status is ContextGoalStatus.PENDING
    assert completion.execution_status is ContextExecutionStatus.IDLE
    assert completion.output is None
    assert completion.error is None
    assert completion.duration_ms is None
    if wait:
        assert runtime.subscription.closed
        assert runtime.subscription.receives == 0
    else:
        assert runtime.subscription is None


@pytest.mark.anyio
async def test_observation_catches_a_completion_committed_during_subscription():
    final = settle_goal(state(steps=True, typed=True))

    class CatchupRuntime(Runtime):
        def subscribe(self, context_id):
            subscription = super().subscribe(context_id)
            self.current = self.final
            return subscription

    runtime = CatchupRuntime(final=final)
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    assert result.unwrap().status is ContextGoalStatus.RETURNED
    assert result.unwrap().output == {"answer": 42}
    assert runtime.subscription.receives == 0
    assert runtime.subscription.closed


@pytest.mark.anyio
async def test_wait_observes_log_advance_then_releases_its_subscription():
    runtime = Runtime(final=settle_goal(state(steps=True, typed=True)))
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    assert result.unwrap().status is ContextGoalStatus.RETURNED
    assert runtime.subscription.receives == 1
    assert runtime.subscription.closed


@pytest.mark.anyio
async def test_a_poll_reports_working_without_waiting_for_a_goal():
    runtime = Runtime()
    result = await observe(runtime)
    assert isinstance(result, Success), result
    assert result.unwrap().status is ContextGoalStatus.PENDING
    assert result.unwrap().execution_status is ContextExecutionStatus.WORKING
    assert runtime.subscription is None


@pytest.mark.parametrize("projected", [False, True])
def test_only_a_recorded_typed_goal_return_supplies_output(projected):
    current = settle_goal(state(steps=True, typed=True), projected=projected)
    completion = report(current)
    assert completion.status is ContextGoalStatus.RETURNED
    assert completion.output == ({"answer": 42} if projected else "retained excerpt")
    assert completion.error is None
    assert completion.duration_ms == 2000


@pytest.mark.parametrize(
    "summary", [None, "Read configuration and changed the schedule"]
)
def test_summary_and_step_times_come_from_settled_context_steps(summary):
    completion = report(state(steps=True, summary=summary))
    assert completion.summary == summary
    assert completion.own_step_count == 1
    assert completion.step_count == 1
    assert completion.active_duration_ms == 2000


@pytest.mark.parametrize(
    ("origin", "code"),
    [
        (RunFailureClaimOrigin.AGENT_CLAIMED, ContextGoalErrorCode.RUN_FAILURE),
        (RunFailureClaimOrigin.SYSTEM_LIMIT, ContextGoalErrorCode.LIMIT_KILLED),
        (RunFailureClaimOrigin.SYSTEM_TERMINAL, ContextGoalErrorCode.INFRA_FAILURE),
    ],
)
def test_goal_failure_classification_uses_its_recorded_origin(origin, code):
    current = settle_goal(state(steps=True, typed=True), origin=origin)
    completion = report(current)
    assert completion.status is ContextGoalStatus.FAILED
    assert completion.error.code is code
    assert completion.error.message == "Goal failed"
    assert completion.output is None


@pytest.mark.parametrize(
    ("origin", "code"),
    [
        (RunFailureClaimOrigin.AGENT_CLAIMED, ContextGoalErrorCode.RUN_FAILURE),
        (RunFailureClaimOrigin.SYSTEM_LIMIT, ContextGoalErrorCode.LIMIT_KILLED),
        (RunFailureClaimOrigin.SYSTEM_TERMINAL, ContextGoalErrorCode.INFRA_FAILURE),
        (None, ContextGoalErrorCode.RUN_FAILURE),
    ],
)
def test_a_pending_goal_states_its_finally_failed_execution(origin, code):
    current = state(phase=RunPhase.FAILED)
    current = current.model_copy(
        update={
            "runs": (
                current.run(RUN).model_copy(
                    update={
                        "error": RunFailure(
                            category=ErrorCategory.EXECUTION_FAILED,
                            developer=DeveloperDiagnostic(summary="Execution failed"),
                            agent_sentence="Execution failed",
                            exit_code=1,
                        ),
                        "failure_claim_origin": origin,
                    }
                ),
            )
        }
    )
    completion = report(current)
    assert completion.status is ContextGoalStatus.PENDING
    assert completion.error == completion.execution_error
    assert completion.execution_status is ContextExecutionStatus.FAILED
    assert completion.execution_error.code is code
    assert completion.execution_error.message == "Execution failed"


def creator(context_id=CTX, execution_id=RUN):
    return ContextGoalCreator(
        context_id=context_id,
        execution_id=execution_id,
        operation_id=OperationId(f"created-{context_id}"),
    )


def test_goal_family_uses_creator_edges_across_execution_boundaries():
    root = state()
    child = state(
        context_id=ContextId("child"), run_id=RunId("child-run"), creator=creator()
    )
    descendant = state(
        context_id=ContextId("descendant"),
        run_id=RunId("descendant-run"),
        creator=creator(ContextId("child"), RunId("earlier-child-run")),
    )
    unrelated = state(context_id=ContextId("unrelated"))
    assert [
        member.record.context_id
        for member in goal_family((unrelated, descendant, root, child), CTX)
    ] == [CTX, ContextId("child"), ContextId("descendant")]


@pytest.mark.parametrize("bad", ["duplicate", "missing"])
def test_goal_family_refuses_duplicate_or_missing_root_snapshots(bad):
    current = state()
    with pytest.raises((ValueError, LookupError)):
        goal_family((current, current) if bad == "duplicate" else (), CTX)


@pytest.mark.parametrize(
    "usage",
    [
        UsageMetrics(),
        UsageMetrics(input_tokens=0, output_tokens=0, total_tokens=0),
        UsageMetrics(
            input_tokens=100, cached_input_tokens=0, output_tokens=2, total_tokens=102
        ),
    ],
)
def test_usage_distinguishes_missing_measurements_from_reported_zero(usage):
    current = state(steps=True)
    current = current.model_copy(
        update={
            "operations": NativeOperationState(operations=(operation(usage=usage),))
        }
    )
    completion = report(current)
    assert completion.usage.input_tokens == usage.input_tokens
    assert completion.usage.cached_input_tokens == usage.cached_input_tokens
    assert completion.usage.output_tokens == usage.output_tokens
    assert completion.usage.total_tokens == usage.total_tokens


@pytest.mark.anyio
async def test_context_usage_and_steps_include_goal_children_only():
    current = state(steps=True)
    current = current.model_copy(
        update={
            "operations": NativeOperationState(
                operations=(operation(usage=UsageMetrics(input_tokens=2)),)
            )
        }
    )
    child = state(
        context_id=ContextId("child"),
        run_id=RunId("child-run"),
        creator=creator(),
        steps=True,
    )
    child = child.model_copy(
        update={
            "operations": NativeOperationState(
                operations=(
                    operation(
                        ctx=ContextId("child"),
                        run=RunId("child-run"),
                        usage=UsageMetrics(input_tokens=3),
                    ),
                )
            )
        }
    )
    unrelated = state(
        context_id=ContextId("unrelated"), run_id=RunId("unrelated-run"), steps=True
    )
    unrelated = unrelated.model_copy(
        update={
            "operations": NativeOperationState(
                operations=(
                    operation(
                        ctx=ContextId("unrelated"),
                        run=RunId("unrelated-run"),
                        usage=UsageMetrics(input_tokens=100),
                    ),
                )
            )
        }
    )
    runtime = Runtime(current=current, extra=(child, unrelated))
    result = await observe(runtime)
    assert isinstance(result, Success), result
    completion = result.unwrap()
    assert completion.usage.input_tokens == 5
    assert completion.own_step_count == 1
    assert completion.step_count == 2
    assert completion.active_duration_ms == 4000


def captured_arguments(before, after, *, path="/notes.md", captured=True):
    return {
        "path": path,
        "before_status": "captured" if captured else "over_threshold",
        "before_text": before if captured else None,
        "after_status": "captured" if captured else "not_utf8",
        "after_text": after if captured else None,
    }


@pytest.mark.parametrize("captured", [True, False])
def test_changed_files_keep_first_before_last_after_and_uncaptured_null(captured):
    current = state(steps=True)
    current = current.model_copy(
        update={
            "operations": NativeOperationState(
                operations=(
                    operation(
                        arguments=captured_arguments(
                            "before\n", "middle\n", captured=captured
                        )
                    ),
                    operation(
                        arguments=captured_arguments(
                            "middle\n", "after\n", captured=captured
                        ),
                        index=1,
                    ),
                )
            )
        }
    )
    (changed,) = report(current).changed_files
    assert changed.before_hash == (
        sha256(b"before\n").hexdigest() if captured else None
    )
    assert changed.after_hash == (sha256(b"after\n").hexdigest() if captured else None)
    assert (changed.unified_diff is not None) == captured
    if captured:
        assert (
            changed.unified_diff
            == "--- /notes.md\n+++ /notes.md\n@@ -1 +1 @@\n-before\n+after\n"
        )


@pytest.mark.parametrize(
    "phase", [OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING]
)
@pytest.mark.parametrize("earlier_write", [False, True])
def test_live_report_withholds_pending_file_evidence_until_its_actual_completion(
    phase, earlier_write
):
    current = state(phase=RunPhase.RUNNING, steps=True)
    confirmed = operation(arguments=captured_arguments("before\n", "middle\n"))
    completed = operation(arguments=captured_arguments("middle\n", "after\n"), index=1)
    pending = completed.model_copy(
        update={
            "phase": phase,
            "outcome": None,
            "terminal_message_id": None,
            "terminal_at": None,
            "result": None,
        }
    )
    prior = (confirmed,) if earlier_write else ()
    live = current.steps[0].model_copy(
        update={
            "terminal_message_id": None,
            "terminal_at": None,
            "terminal": None,
            "execution": None,
        }
    )
    current = validated_conversation_state(
        current,
        {
            "steps": (live,),
            "operations": NativeOperationState(operations=(*prior, pending)),
        },
    )
    before = report(current)
    assert before.execution_status is ContextExecutionStatus.WORKING
    assert before.status is ContextGoalStatus.PENDING
    if earlier_write:
        (existing,) = before.changed_files
        assert tuple(write.change.operation_ids for write in existing.writes) == (
            (confirmed.operation_id,),
        )
        assert existing.after_hash == sha256(b"middle\n").hexdigest()
    else:
        assert before.changed_files == ()
    settled = current.model_copy(
        update={"operations": NativeOperationState(operations=(*prior, completed))}
    )
    (changed,) = report(settled).changed_files
    assert changed.writes[-1].change.operation_ids == (completed.operation_id,)
    assert changed.writes[-1].terminal_at == completed.terminal_clock
    assert changed.writes[-1].step_seq == settled.step(STEP).seq
    assert "step_id" not in changed.writes[-1].model_dump(mode="json")
    assert changed.after_hash == sha256(b"after\n").hexdigest()


def test_same_clock_conflicting_child_writes_keep_attribution_without_a_diff():
    root = state(steps=True)
    child = state(
        context_id=ContextId("child"),
        run_id=RunId("child-run"),
        creator=creator(),
        steps=True,
    )
    root = root.model_copy(
        update={
            "operations": NativeOperationState(
                operations=(
                    operation(
                        arguments=captured_arguments(
                            "before", "parent", path="/shared.md"
                        )
                    ),
                )
            )
        }
    )
    child = child.model_copy(
        update={
            "operations": NativeOperationState(
                operations=(
                    operation(
                        ctx=ContextId("child"),
                        run=RunId("child-run"),
                        arguments=captured_arguments(
                            "before", "child", path="/shared.md"
                        ),
                    ),
                )
            )
        }
    )
    (changed,) = report(root, family=goal_family((root, child), CTX)).changed_files
    assert changed.before_hash is None
    assert changed.after_hash is None
    assert changed.unified_diff is None
    assert {write.context_id for write in changed.writes} == {CTX, ContextId("child")}
    assert all(
        write.change.operation_ids == (OperationId("operation-0"),)
        for write in changed.writes
    )
    assert {write.change.diff.new_text for write in changed.writes} == {
        "parent",
        "child",
    }


def diagnostic(code, index, *, run_id=RUN):
    return RuntimeDiagnosticRecord(
        diagnostic_id=str(index),
        severity=RuntimeDiagnosticSeverity.WARNING,
        code=code,
        occurred_at=index,
        summary="Provider evidence",
        context_id=CTX,
        run_id=run_id,
        provider_category="rate_limit",
        provider_code="rate_limit",
        cause_type="RateLimitError",
    )


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("goal_failed", [False, True])
def test_failure_provider_classification_uses_the_exact_execution_diagnostic(
    present, goal_failed
):
    current = state(phase=RunPhase.FAILED, steps=True, typed=True)
    if goal_failed:
        current = settle_goal(current, origin=RunFailureClaimOrigin.SYSTEM_TERMINAL)
    diagnostics = (
        diagnostic(
            RuntimeDiagnosticCode.INFERENCE_FAILED, 1, run_id=RunId("unrelated")
        ),
        *((diagnostic(RuntimeDiagnosticCode.INFERENCE_FAILED, 2),) if present else ()),
    )
    completion = report(current, diagnostics=diagnostics)
    error = completion.error if goal_failed else completion.execution_error
    assert error.provider_category == ("rate_limit" if present else None)
    assert error.provider_code == ("rate_limit" if present else None)
    assert error.cause_type == ("RateLimitError" if present else None)


def test_retry_count_and_empty_usage_preserve_actual_measurements():
    current = state()
    diagnostics = (
        diagnostic(RuntimeDiagnosticCode.INFERENCE_RETRY, 1),
        diagnostic(RuntimeDiagnosticCode.INFERENCE_RETRY_EXHAUSTED, 2),
    )
    completion = report(current, diagnostics=diagnostics)
    assert completion.retry_count == 2
    assert completion.changed_files == ()
    empty = report(current)
    assert empty.retry_count == 0
    assert empty.usage.total_tokens is None


def test_report_usage_includes_recorded_context_execution_naming():
    current = state(steps=True)
    current = current.model_copy(
        update={
            "operations": NativeOperationState(
                operations=(operation(usage=UsageMetrics(input_tokens=2)),)
            ),
            "run_names": (
                RunNameEntry(
                    run_id=RUN,
                    record=RunNameRecord(
                        name="Compute",
                        source=RunNameSource.AUTO,
                        model_id="test-model",
                        usage=UsageMetrics(input_tokens=3),
                    ),
                ),
            ),
        }
    )
    assert report(current).usage.input_tokens == 5


@pytest.mark.parametrize("failed", [False, True])
def test_followup_execution_keeps_the_previously_settled_goal(failed):
    current = settle_goal(
        state(steps=True, typed=True),
        origin=RunFailureClaimOrigin.AGENT_CLAIMED if failed else None,
    )
    before = report(current)
    lineage = ContextLineage(nodes=(current.record,))
    following = admit_run(
        current,
        RunInvocation(
            context_id=CTX,
            run_id=RunId("followup"),
            operation_id=OperationId("followup"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(current),
        system_recovery_ceiling=3,
    )
    after = report(following)
    assert after.status is before.status
    assert after.output == before.output
    assert after.error == before.error
    assert after.duration_ms == before.duration_ms
    assert after.execution_status is ContextExecutionStatus.WORKING


def _approval_file(path: str) -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=InstanceId("completion-fixture"),
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=path,
        ),
        level=PermissionLevel.READ,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "association",
    [
        "explicit",
        "pending_pairs",
        "private_ids",
        "another_card",
        "live_operation",
        "settled_operation",
    ],
)
async def test_public_wait_follows_the_actual_approval_waiter(association):
    current = state(
        phase=RunPhase.RUNNING, mode=RunInteractionMode.NON_INTERACTIVE, steps=True
    )
    live_step = current.steps[-1].model_copy(
        update={
            "terminal_message_id": None,
            "terminal_at": None,
            "terminal": None,
            "execution": None,
        }
    )
    requirements = (_approval_file("/notes.md"), _approval_file("/other.md"))
    message_id = MessageId("pending-objects")
    source_operation = NativeOperationRecord.model_validate(operation().model_dump())
    origin = CommunicationOrigin(context_id=CTX, run_id=RUN, step_id=STEP)
    if association in {"live_operation", "settled_operation"}:
        origin = OperationCommunicationOrigin(
            context_id=CTX,
            run_id=RUN,
            step_id=STEP,
            operation_id=source_operation.operation_id,
            goal_epoch=current.record.permission_goal_epoch,
        )
    if association == "live_operation":
        source_operation = source_operation.model_copy(
            update={
                "phase": OperationPhase.EXECUTING,
                "outcome": None,
                "terminal_message_id": None,
                "terminal_at": None,
                "result": None,
            }
        )
    elif association in {"pending_pairs", "private_ids", "another_card"}:
        card = (
            MessageId("different-card") if association == "another_card" else message_id
        )
        error = permission_failure(
            PermissionRequiredError(
                requirements=requirements,
                request_message_ids=(card, card),
                disclosure=PermissionDisclosureContext(
                    kind=PermissionDisclosure.MODEL_CONFIGURATION,
                    model_id="actual-model",
                )
                if association == "private_ids"
                else PermissionDisclosureContext(),
            ),
            operation_id=source_operation.operation_id,
        )
        source_operation = source_operation.model_copy(
            update={
                "outcome": OperationOutcome.FAILED,
                "result": None,
                "error": error,
            }
        )
    pending = PostedCommunicationMessage(
        message_id=message_id,
        channel_id=operator_channel_id(CTX),
        sender_endpoint_id=context_endpoint_id(CTX),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=CTX,
            run_id=RUN,
            request=ApprovalRequest(
                intent=InteractionIntent.APPROVAL,
                goal_epoch=current.record.permission_goal_epoch,
                permissions=(
                    PermissionRequest(
                        requirements=requirements, reason="Read exact files"
                    ),
                ),
            ),
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(4),
        origin=origin,
    )
    current = validated_conversation_state(
        current,
        {
            "steps": (live_step,),
            "operations": NativeOperationState(
                operations=() if association == "explicit" else (source_operation,)
            ),
            "communication": current.communication.model_copy(
                update={"messages": (pending,)}
            ),
        },
    )
    runtime = Runtime(current=current)
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    held = association in {"pending_pairs", "private_ids", "live_operation"}
    assert runtime.subscription.receives == (0 if held else 1)
    if held:
        assert result.unwrap().interaction.message_id == pending.message_id
    else:
        assert result.unwrap().interaction is None


@pytest.mark.anyio
@pytest.mark.parametrize("approval", [False, True])
@pytest.mark.parametrize("interactive", [False, True])
async def test_only_noninteractive_wait_returns_an_owned_pending_request(
    approval, interactive
):
    current = state(
        phase=RunPhase.WAITING,
        mode=RunInteractionMode.INTERACTIVE
        if interactive
        else RunInteractionMode.NON_INTERACTIVE,
        steps=True,
    )
    request = (
        ApprovalRequest(
            intent=InteractionIntent.APPROVAL,
            title="Read file",
            goal_epoch=current.record.permission_goal_epoch,
            permissions=(
                PermissionRequest(
                    requirements=(_approval_file("/notes.md"),), reason="Read"
                ),
            ),
        )
        if approval
        else ConfirmationRequest(
            intent=InteractionIntent.CONFIRMATION,
            title="Confirm",
            body="Proceed",
        )
    )
    pending = PostedCommunicationMessage(
        message_id=MessageId("pending"),
        channel_id=operator_channel_id(CTX),
        sender_endpoint_id=context_endpoint_id(CTX),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=CTX,
            run_id=RUN,
            request=request,
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(4),
        origin=CommunicationOrigin(context_id=CTX, run_id=RUN, step_id=STEP),
    )
    current = current.model_copy(
        update={
            "communication": current.communication.model_copy(
                update={"messages": (pending,)}
            )
        }
    )
    runtime = Runtime(current=current)
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    completion = result.unwrap()
    assert completion.status is ContextGoalStatus.PENDING
    if interactive:
        assert completion.execution_status is ContextExecutionStatus.IDLE
        assert runtime.subscription.receives == 1
    else:
        assert completion.execution_status is ContextExecutionStatus.WAITING
        assert completion.interaction.message_id == pending.message_id
        assert completion.interaction.channel_id == pending.channel_id
        assert completion.interaction.title == request.title
        assert completion.interaction.body == ("" if approval else "Proceed")
        assert completion.duration_ms is None
        assert runtime.subscription.receives == 0
        assert runtime.current.communication == current.communication
    assert runtime.subscription.closed


@pytest.mark.anyio
@pytest.mark.parametrize("mode", list(RunInteractionMode))
async def test_unwaked_wait_returns_only_to_a_noninteractive_requester(mode):
    runtime = Runtime(current=state(phase=RunPhase.WAITING, mode=mode))
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    assert result.unwrap().status is ContextGoalStatus.PENDING
    assert result.unwrap().execution_status is (
        ContextExecutionStatus.WAITING
        if mode is RunInteractionMode.NON_INTERACTIVE
        else ContextExecutionStatus.IDLE
    )
    assert result.unwrap().interaction is None
    assert runtime.subscription.receives == (
        0 if mode is RunInteractionMode.NON_INTERACTIVE else 1
    )
    assert runtime.subscription.closed


def apply_context_fact(
    current: ContextState, message: Message, position: LogPosition
) -> ContextState:
    definitions = Runtime().definitions(current.record.context_id)
    version = SchemaVersion(1)
    reduced = definitions.resolve(message.meta.name, version).reducer(current, message)
    return ContextState.model_validate(
        finish_context_message(
            reduced,
            position=position,
            schema_version=version,
            message=message,
            definitions=definitions,
        )
    )


def parked_with_timer() -> ContextState:
    current = state(phase=RunPhase.WAITING, mode=RunInteractionMode.NON_INTERACTIVE)
    (registered,) = decide_register_event_subscription(
        RegisterEventSubscription(
            subscription=EventSubscription(
                filesystem_source=None,
                subscription_id=SubscriptionId("timer"),
                owner_context_id=CTX,
                registered_by_run_id=RUN,
                source=TimerAtSource(fire_at=100),
                action=MsgActionSpec(text="wake"),
                origin=EventSubscriptionOrigin.AGENT,
            ),
            event_message_id=MessageId("timer-registered"),
            schedule_message_id=MessageId("schedule-registered"),
            occurred_at=OccurredAt(99),
        ),
        current.events,
        current.schedules,
        owner_ended=False,
    )
    return apply_context_fact(current, registered, LogPosition(1))


@pytest.mark.anyio
async def test_a_declared_timer_keeps_a_noninteractive_observer_waiting():
    runtime = Runtime(current=parked_with_timer())
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    assert result.unwrap().execution_status is ContextExecutionStatus.IDLE
    assert runtime.subscription.receives == 1
    assert runtime.subscription.closed


@pytest.mark.anyio
@pytest.mark.parametrize("window", ["awaiting_admission", "admitted", "consumed"])
async def test_fired_timer_waits_for_admission_without_replaying_its_old_origin(window):
    current = parked_with_timer()
    (schedule,) = current.schedules.schedules
    (message,) = decide_fire_event_timer(
        FireEventTimer(
            schedule_id=schedule.schedule_id,
            fired_at=OccurredAt(101),
            schedule_message_id=MessageId("schedule-fired"),
            event_message_id=MessageId("timer-fired"),
            next_schedule_message_id=None,
        ),
        current.events,
        current.schedules,
    )
    current = apply_context_fact(current, message, LogPosition(2))
    if window != "awaiting_admission":
        run = current.runs[0]
        current = current.model_copy(
            update={
                "runs": (
                    run.model_copy(
                        update={
                            "invocation": run.invocation.model_copy(
                                update={"wake_message_id": message.meta.id}
                            )
                        }
                    ),
                )
            }
        )
    if window == "consumed":
        current = carry_pending_input(current, RUN)
        current = current.model_copy(
            update={
                "inbox": current.inbox.model_copy(
                    update={
                        "deliveries": tuple(
                            delivery.model_copy(
                                update={"phase": RunInboxDeliveryPhase.CONSUMED}
                            )
                            for delivery in current.inbox.deliveries
                        )
                    }
                )
            }
        )
    runtime = Runtime(current=current)
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    assert runtime.subscription.receives == (1 if window == "awaiting_admission" else 0)
    assert result.unwrap().execution_status is (
        ContextExecutionStatus.IDLE
        if window == "awaiting_admission"
        else ContextExecutionStatus.WAITING
    )
    assert runtime.subscription.closed


@pytest.mark.anyio
async def test_cancelling_the_last_timer_releases_a_noninteractive_waiter():
    current = parked_with_timer()
    timer = current.events.subscriptions[0]
    messages = decide_cancel_event_subscription(
        CancelEventSubscription(
            subscription_id=timer.subscription.subscription_id,
            event_message_id=MessageId("timer-cancelled"),
            schedule_message_id=MessageId("schedule-cancelled"),
            occurred_at=OccurredAt(99),
        ),
        current.events,
        current.schedules,
    )
    final = current
    for position, message in enumerate(messages, start=2):
        final = apply_context_fact(final, message, LogPosition(position))
    runtime = Runtime(current=current, final=final)
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    assert result.unwrap().status is ContextGoalStatus.PENDING
    assert result.unwrap().execution_status is ContextExecutionStatus.WAITING
    assert runtime.subscription.receives == 1
    assert runtime.subscription.closed


@pytest.mark.anyio
@pytest.mark.parametrize("phase", [RunPhase.CANCELLED, RunPhase.FAILED])
async def test_stopped_execution_releases_wait_without_inventing_a_goal_outcome(phase):
    runtime = Runtime(final=state(phase=phase))
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    assert result.unwrap().status is ContextGoalStatus.PENDING
    # A finally failed execution states its error on the pending goal.
    assert (result.unwrap().error is None) is (phase is RunPhase.CANCELLED)
    assert runtime.subscription.receives == 1
    assert runtime.subscription.closed


@pytest.mark.anyio
async def test_paused_context_reports_its_pending_goal_without_waiting():
    current = state(phase=RunPhase.PAUSED)
    current = current.model_copy(
        update={"record": current.record.model_copy(update={"paused": True})}
    )
    runtime = Runtime(current=current)
    result = await observe(runtime, wait=True)
    assert isinstance(result, Success), result
    assert result.unwrap().status is ContextGoalStatus.PENDING
    assert result.unwrap().execution_status is ContextExecutionStatus.PAUSED
    assert runtime.subscription.receives == 0
    assert runtime.subscription.closed


@pytest.mark.anyio
async def test_wait_deadline_closes_the_subscription_and_preserves_work():
    entered = anyio.Event()

    class BlockedSubscription(Subscription):
        async def receive(self):
            entered.set()
            await anyio.sleep_forever()

    class BlockedRuntime(Runtime):
        def subscribe(self, context_id):
            self.subscription = BlockedSubscription(self)
            return self.subscription

    runtime = BlockedRuntime(deadline_seconds=0.05)
    original = runtime.current
    result = await observe(runtime, wait=True)
    assert entered.is_set()
    assert isinstance(result, Failure), result
    assert isinstance(result.failure(), TimeoutBoundaryError)
    assert runtime.current is original
    assert runtime.subscription.closed


@pytest.mark.anyio
async def test_caller_cancellation_closes_the_wait_without_cancelling_context_work():
    entered = anyio.Event()
    cancellation_observed = anyio.Event()

    class BlockedSubscription(Subscription):
        async def receive(self):
            entered.set()
            await anyio.sleep_forever()

    class BlockedRuntime(Runtime):
        def subscribe(self, context_id):
            self.subscription = BlockedSubscription(self)
            return self.subscription

    runtime = BlockedRuntime()
    original = runtime.current

    async def waiter():
        try:
            await observe(runtime, wait=True)
        except anyio.get_cancelled_exc_class():
            cancellation_observed.set()
            raise

    async with anyio.create_task_group() as group:
        group.start_soon(waiter)
        await entered.wait()
        group.cancel_scope.cancel()
    assert cancellation_observed.is_set()
    assert runtime.current is original
    assert runtime.subscription.closed
