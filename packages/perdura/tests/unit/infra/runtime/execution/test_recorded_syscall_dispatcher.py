from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.long_context_history import long_context
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.python_values import InMemoryPythonValueRepository
from perdura.abi.execution.context_operations import (
    ContextCreateReceipt,
    ContextHostOperation,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.effect_deadline import current_effect_barrier
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_UNLINK,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.long_text import parse_long_text_marker
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import (
    AUTHORIZATION_WAIT_DEFERRED,
    CodeRunOperationOrigin,
    OperationOrigin,
    OperationOutcome,
    OperationPhase,
    RecordedSyscallCancelled,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    RecordedSyscallTimedOut,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.tool_outcome import (
    TOOL_OUTCOME_ARGUMENT,
    TOOL_OUTCOME_SYSCALL,
    ToolOutcomeReport,
    ToolRaised,
    ToolReturned,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.hooks import HookPhase, HookRefusal, HookResult
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.media import (
    MediaBoundaryError,
    MediaPresentationKind,
    MediaProviderDiagnostic,
)
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    FilesystemPermissionObject,
    NetworkNamespace,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionWaitDeferredError,
)
from perdura.abi.plugin.security import SecretMaskedError, secret_mask
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    BoundVfsSyscallExecutor,
    EffectBarrierRefused,
    RecordedSandboxSyscallDispatcher,
    cancelled_authorization_error,
    normalize_vfs_error,
    step_operation_origin,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    UnpublishedHostStorageError,
)
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.code_run_state import (
    CodeGoalRevision,
    CodeRunClaim,
    CodeRunId,
    CodeRunState,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.context.work.state import (
    WorkRefusal,
    WorkTransitionError,
    WorkWaitRefusal,
)
from perdura.kernel.execution.captured_write_messages import captured_write_arguments
from perdura.kernel.execution.python_value import PythonValueRepository
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RECORD_SYSCALL_TIMED_OUT,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallOutcomeUnknown,
    RecordSyscallRequest,
    RecordSyscallSuccess,
    RecordSyscallTimedOut,
    decide_record_execution_started,
    decide_record_failure,
    decide_record_outcome_unknown,
    decide_record_request,
    decide_record_success,
    decide_record_timed_out,
)
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.plugins.builtin.context.workspace_management import (
    WorkspaceStoreSecretTool,
)
from perdura.plugins.builtin.shell.driver import ShellSessionHandle
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    StepId,
)
from perdura.primitive.text import OBSERVATION_TEXT_CHAR_LIMIT


@dataclass
class _Access:
    state: ContextState = field(
        default_factory=lambda: ContextState(
            record=ContextRecord(
                context_id=ContextId("job-1"),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Owner",
                goal="",
            ),
        )
    )
    commands: list[Command] = field(default_factory=list)
    emitted_messages: list[object] = field(default_factory=list)

    def resident_state(self, context_id: ContextId) -> ContextState:
        del context_id
        return self.state

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        del deadline
        del context_id
        self.commands.append(command)
        if command.name == RECORD_SYSCALL_REQUEST:
            payload = RecordSyscallRequest.model_validate(command.data)
            messages = decide_record_request(payload, origin_is_active=True)
        elif command.name == RECORD_SYSCALL_SUCCESS:
            payload = RecordSyscallSuccess.model_validate(command.data)
            visible = (
                PluginToolResultPayload.model_validate(payload.visible_payload)
                if payload.visible_name is not None
                else None
            )
            messages = decide_record_success(
                payload,
                self.state.operations,
                visible_payload=visible,
            )
        elif command.name == RECORD_SYSCALL_EXECUTION_STARTED:
            payload = RecordSyscallExecutionStarted.model_validate(command.data)
            messages = decide_record_execution_started(
                payload,
                self.state.operations,
            )
        elif command.name == RECORD_SYSCALL_OUTCOME_UNKNOWN:
            payload = RecordSyscallOutcomeUnknown.model_validate(command.data)
            messages = decide_record_outcome_unknown(
                payload,
                self.state.operations,
            )
        elif command.name == RECORD_SYSCALL_TIMED_OUT:
            payload = RecordSyscallTimedOut.model_validate(command.data)
            messages = decide_record_timed_out(payload, self.state.operations)
        else:
            payload = RecordSyscallFailure.model_validate(command.data)
            visible = (
                PluginToolResultPayload.model_validate(payload.visible_payload)
                if payload.visible_name is not None
                else None
            )
            messages = decide_record_failure(
                payload,
                self.state.operations,
                visible_payload=visible,
            )
        self.emitted_messages.extend(messages)
        operations = self.state.operations
        for message in messages:
            if str(message.meta.name).startswith("syscall."):
                operations = reduce_syscall_message(operations, message)
        self.state = self.state.model_copy(update={"operations": operations})
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(len(messages)),
            message_ids=tuple(message.meta.id for message in messages),
        )

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        raise AssertionError(f"subscription not expected for {context_id}")


@dataclass
class _Effect:
    calls: list[SyscallRequest] = field(default_factory=list)
    error: RuntimeError | None = None
    outcome: RecordedSyscallOutcome | None = None
    expected_origin: OperationOrigin = field(
        default_factory=lambda: StepOperationOrigin(step_id=StepId("step-1"))
    )

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallOutcome:
        del deadline, step_index
        assert operation_id == OperationId("operation-2")
        assert origin == self.expected_origin
        assert step_id == StepId("step-1")
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        if self.outcome is not None:
            return self.outcome
        return RecordedSyscallSuccess(result=SyscallResult(value={"answer": 42}))


def _request() -> SandboxSyscallRequest:
    return SandboxSyscallRequest(
        operation_id=OperationId("operation-2"),
        step_id=StepId("step-1"),
        deadline_at=OccurredAt(30.0),
        name=SyscallName("tool.answer"),
        tool_name="answer",
        arguments={"question": "life"},
    )


def _context_create_request() -> SandboxSyscallRequest:
    return SandboxSyscallRequest(
        operation_id=OperationId("operation-2"),
        step_id=StepId("step-1"),
        deadline_at=OccurredAt(30.0),
        name=SyscallName(ContextHostOperation.CREATE.value),
        tool_name="create",
        arguments={"goal": "return a value"},
    )


def _tool_outcome_request(report: ToolOutcomeReport) -> SandboxSyscallRequest:
    return SandboxSyscallRequest(
        operation_id=OperationId("operation-2"),
        step_id=StepId("step-1"),
        deadline_at=OccurredAt(30.0),
        name=TOOL_OUTCOME_SYSCALL,
        tool_name="answer",
        arguments={TOOL_OUTCOME_ARGUMENT: report.model_dump(mode="json")},
    )


async def test_context_creation_returns_its_receipt_while_the_goal_operation_stays_pending() -> (
    None
):
    access = _Access()
    effect = _Effect(
        outcome=RecordedSyscallSuccess(
            result=SyscallResult(
                value={
                    "context_id": "child-context",
                    "operation_id": "operation-2",
                }
            )
        )
    )
    dispatch = _dispatcher(access, effect)

    reply = await dispatch(_context_create_request())

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    receipt = ContextCreateReceipt.model_validate(reply.outcome.result.value)
    assert receipt.context_id == ContextId("child-context")
    assert receipt.operation_id == OperationId("operation-2")
    operation = access.state.operations.require(OperationId("operation-2"))
    assert operation.phase is OperationPhase.EXECUTING
    assert operation.outcome is None
    assert [command.name for command in access.commands] == [
        RECORD_SYSCALL_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
    ]


@pytest.mark.anyio
async def test_an_unknown_outcome_names_its_call_with_masked_arguments() -> None:
    effect = _Effect(error=RuntimeError("provider unavailable"))
    dispatcher = _dispatcher(_Access(), effect, secret_parameters=lambda _: ("token",))
    request = _request().model_copy(
        update={"arguments": {"to": "Carol", "token": "plain-secret"}}
    )

    reply = await dispatcher(request)

    assert isinstance(reply.outcome, RecordedSyscallOutcomeUnknown)
    sentence = reply.outcome.error.agent_sentence
    assert "to='Carol'" in sentence
    assert "plain-secret" not in repr(reply)


async def test_pending_context_goal_replays_the_same_creation_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    access = _Access()
    effect = _Effect(
        outcome=RecordedSyscallSuccess(
            result=SyscallResult(
                value={
                    "context_id": "child-context",
                    "operation_id": "operation-2",
                }
            )
        )
    )
    dispatch = _dispatcher(access, effect)
    source = long_context(runs=1, steps_per_run=1, messages_per_run=0).state.steps[0]
    step = source.model_copy(
        update={
            "context_id": ContextId("job-1"),
            "run_id": RunId("task-1"),
            "step_id": StepId("step-1"),
        }
    )
    access.state = access.state.model_copy(update={"steps": (step,)})

    first = await dispatch(_context_create_request())
    replay = await dispatch(_context_create_request())

    assert isinstance(first.outcome, RecordedSyscallSuccess)
    assert isinstance(replay.outcome, RecordedSyscallSuccess)
    assert replay == first
    receipt = ContextCreateReceipt.model_validate(replay.outcome.result.value)
    assert receipt.context_id == ContextId("child-context")
    assert receipt.operation_id == OperationId("operation-2")
    assert len(effect.calls) == 1
    operation = access.state.operations.require(OperationId("operation-2"))
    assert operation.phase is OperationPhase.EXECUTING
    assert operation.outcome is None
    assert [command.name for command in access.commands] == [
        RECORD_SYSCALL_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
    ]


_TEST_RUN_ID = RunId("task-1")


def _dispatcher(
    access: _Access,
    effect: _Effect,
    *,
    run_id: RunId | None = _TEST_RUN_ID,
    value_repository: PythonValueRepository | None = None,
    secret_parameters: Callable[[str], tuple[str, ...]] = lambda _: (),
    hook_registry: RuntimeHookRegistry | None = None,
) -> RecordedSandboxSyscallDispatcher:
    return RecordedSandboxSyscallDispatcher(
        goal_grants=GoalApprovalGrants(),
        context_id=ContextId("job-1"),
        run_id=run_id,
        access=access,
        executor=effect,
        argument_normalizer=IdentitySandboxSyscallArgumentNormalizer(),
        visible_tool_owner=lambda tool_name: PluginName("primitives"),
        result_authority=lambda _tool_name: MessageAuthority.RUNTIME,
        hook_registry=hook_registry or RuntimeHookRegistry(),
        clock=lambda: OccurredAt(1.0),
        origin_resolver=step_operation_origin,
        value_repository=value_repository or InMemoryPythonValueRepository(),
        secret_parameters=secret_parameters,
    )


def _apply_settings(boundary: NativeRunOperationBoundary, **values: object) -> None:
    state = boundary.state
    run = state.runs[-1]
    boundary.state = state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(update=values)
                    }
                )
            }
        )
    )


async def _native_network_refusal(tmp_path, *, approval: ApprovalPolicy):
    boundary = NativeRunOperationBoundary(tmp_path)
    _apply_settings(boundary, network=False, approval=approval)
    destination = NetworkDestinationRequirement(host="registry.npmjs.org", port=443)
    requirement = network_endpoint_requirement(
        destination,
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ,
    )
    before = boundary.state.communication.messages
    executor = boundary.executor(
        "network.transport", {}, operation_id=OperationId("operation-2")
    )
    authority = TaskEgressAuthority(admission=executor)
    # Admission is already held, so on-request raises the card instead of waiting.
    async with boundary.coordinator.hold():
        with pytest.raises(NetworkEgressDenied) as captured:
            await authority.authorize(destination, level=PermissionLevel.READ)
    if approval is ApprovalPolicy.NEVER:
        added = [
            message
            for message in boundary.state.communication.messages
            if message not in before
        ]
        assert len(added) == 1
        content = added[0].content
        assert isinstance(content.request, ApprovalRequest)
        assert content.request.waits_for_decision is False
        assert content.request.permissions[0].requirements == (requirement,)
    return boundary, requirement, captured.value


async def test_network_denial_keeps_the_exact_requestable_permission(
    tmp_path: Path,
) -> None:
    boundary, requirement, denial = await _native_network_refusal(
        tmp_path, approval=ApprovalPolicy.ON_REQUEST
    )
    normalized = normalize_vfs_error(
        denial, "WebRequestDriver", operation_id=OperationId("operation-2")
    )
    assert normalized.category is SyscallErrorCategory.POLICY
    assert normalized.code == SyscallErrorCode("object_permission_required")
    assert normalized.details["requirements"] == [requirement.model_dump(mode="json")]
    assert denial.refusal is not None
    error = denial.refusal.to_exception()
    assert isinstance(error, PermissionRequiredError)
    (card_id,) = error.request_message_ids
    posted = boundary.state.communication.posted_message(card_id)
    assert posted.content.request.permissions[0].requirements == (requirement,)
    assert normalized.details["pending_approvals"][0]["request_message_id"] == str(
        card_id
    )


def test_media_boundary_error_preserves_structured_diagnostic() -> None:
    error = MediaBoundaryError(
        MediaProviderDiagnostic(
            location="FileResource._plan_media",
            reason="provider does not support PDF presentation",
            path="/task/report.pdf",
            expected_media_type="application/pdf",
            actual_media_type="application/pdf",
            plan_kind=MediaPresentationKind.UNSUPPORTED,
        )
    )

    normalized = normalize_vfs_error(
        error,
        "FileDriver",
        operation_id=OperationId("operation-media"),
    )

    assert normalized.category is SyscallErrorCategory.VALIDATION
    assert normalized.code == SyscallErrorCode("media_boundary_error")
    assert normalized.details["location"] == "FileResource._plan_media"
    assert normalized.details["reason"] == "provider does not support PDF presentation"
    assert normalized.details["path"] == "/task/report.pdf"
    assert normalized.details["expected_media_type"] == "application/pdf"
    assert normalized.details["actual_media_type"] == "application/pdf"
    assert normalized.details["plan_kind"] == "unsupported"


async def _record_unmatched_request(
    access: _Access,
    request: SandboxSyscallRequest,
) -> None:
    command_id = CommandId("syscall:operation-2:request")
    await access.submit(
        ContextId("job-1"),
        Command(
            command_id=command_id,
            name=RECORD_SYSCALL_REQUEST,
            data=RecordSyscallRequest(
                host_handle_source_operation_id=None,
                operation_id=request.operation_id,
                context_id=ContextId("job-1"),
                run_id=RunId("task-1"),
                origin=StepOperationOrigin(step_id=request.step_id),
                request=SyscallRequest(
                    name=request.name,
                    result_authority=MessageAuthority.RUNTIME,
                    tool_name=request.tool_name,
                    arguments=request.arguments,
                ),
                message_id=derive_message_id(command_id, 0),
                occurred_at=OccurredAt(1.0),
                deadline_at=request.deadline_at,
            ),
        ),
        deadline=LocalDeadline(30.0),
    )


@pytest.mark.anyio
async def test_first_syscall_commits_request_effect_and_success_once() -> None:
    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)

    first = await dispatcher(_request())
    duplicate = _request().model_copy(update={"deadline_at": OccurredAt(1.0)})
    second = await _dispatcher(access, effect)(duplicate)

    assert first == second
    assert isinstance(first.outcome, RecordedSyscallSuccess)
    assert first.outcome.result.value == {"answer": 42}
    assert len(effect.calls) == 1
    assert tuple(command.name for command in access.commands) == (
        RECORD_SYSCALL_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
        RECORD_SYSCALL_SUCCESS,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("goal_changed", [False, True])
async def test_code_run_effect_requires_the_current_claim_authority(
    goal_changed: bool,
) -> None:
    access = _Access()
    context_id = access.state.record.context_id
    claim = CodeRunClaim(
        code_run_id=CodeRunId("code"),
        context_id=context_id,
        claim_id=MessageId("step-1"),
        goal_revision=1,
    )
    origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
    access.state = access.state.model_copy(
        update={
            "code_runs": CodeRunState(
                running=(claim,),
                goal_revision=CodeGoalRevision(value=2 if goal_changed else 1),
            ),
        }
    )
    effect = _Effect(expected_origin=origin)
    request = _request().model_copy(update={"code_run_origin": origin})
    first = await _dispatcher(access, effect, run_id=None)(request)
    second = await _dispatcher(access, effect, run_id=None)(request)
    assert first == second
    record = access.state.operations.require(request.operation_id)
    assert record.run_id is None
    assert record.origin == origin
    if goal_changed:
        assert not effect.calls
        assert record.phase is OperationPhase.REQUEST_COMMITTED
    else:
        assert len(effect.calls) == 1
        assert record.outcome is OperationOutcome.SUCCEEDED


@pytest.mark.anyio
async def test_a_second_dispatcher_cannot_enter_an_effect_that_has_started() -> None:
    access = _Access()
    entered = anyio.Event()
    release = anyio.Event()

    @dataclass
    class _Held(_Effect):
        async def execute(
            self,
            request: SyscallRequest,
            *,
            operation_id: OperationId,
            origin: OperationOrigin,
            step_id: StepId,
            deadline: LocalDeadline,
            step_index: int | None = None,
        ) -> RecordedSyscallSuccess:
            del deadline, step_index, operation_id, origin, step_id
            self.calls.append(request)
            entered.set()
            await release.wait()
            return RecordedSyscallSuccess(result=SyscallResult(value={"answer": 42}))

    held = _Held()
    first = _dispatcher(access, held)
    second = _dispatcher(access, held)
    replies: list[RecordedSyscallSuccess] = []

    async def run_first() -> None:
        reply = await first(_request())
        assert isinstance(reply.outcome, RecordedSyscallSuccess)
        replies.append(reply.outcome)

    async with anyio.create_task_group() as group:
        group.start_soon(run_first)
        await entered.wait()
        other = await second(_request())
        release.set()

    assert len(held.calls) == 1
    assert isinstance(other.outcome, RecordedSyscallOutcomeUnknown)
    assert len(replies) == 1


@pytest.mark.anyio
async def test_a_syscall_a_tool_raised_emits_no_control_plane_message() -> None:
    """A tool's own syscall is an internal execution fact, not its result."""

    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)

    await dispatcher(_request())

    terminal = RecordSyscallSuccess.model_validate(access.commands[-1].data)
    assert terminal.visible_name is None
    assert terminal.visible_schema_version is None
    assert terminal.visible_message_id is None
    assert terminal.visible_payload == {}


@pytest.mark.anyio
async def test_a_returned_tool_value_is_recorded_without_a_second_visible_message() -> (
    None
):
    """The caller receives its value; recording it does not deliver it twice."""

    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)

    reply = await dispatcher(_tool_outcome_request(ToolReturned(value=[{"id": 7}])))

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert reply.outcome.result.value == [{"id": 7}]
    terminal = RecordSyscallSuccess.model_validate(access.commands[-1].data)
    assert terminal.result == reply.outcome.result
    assert terminal.visible_message_id is None
    assert terminal.visible_payload == {}


@pytest.mark.anyio
async def test_a_reported_failure_is_recorded_without_a_second_visible_error() -> None:
    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)

    reply = await dispatcher(
        _tool_outcome_request(
            ToolRaised(
                exception_type="ValueError",
                developer=DeveloperDiagnostic(summary="ValueError('no')"),
                agent_sentence="no",
            )
        )
    )

    assert isinstance(reply.outcome, RecordedSyscallFailure)
    assert reply.outcome.error.code == "visible_tool_call_failed"
    assert reply.outcome.error.developer.summary == "ValueError('no')"
    terminal = RecordSyscallFailure.model_validate(access.commands[-1].data)
    assert terminal.error == reply.outcome.error
    assert terminal.visible_message_id is None
    assert terminal.visible_payload == {}


@pytest.mark.anyio
async def test_a_reported_failure_that_states_itself_reaches_the_row_as_expected() -> (
    None
):
    """EXPFAIL-AUTH-001: a sandbox-local expected failure crosses its sentence on
    ToolRaised; the code and the developer summary are the ones it always had."""

    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)

    reply = await dispatcher(
        _tool_outcome_request(
            ToolRaised(
                exception_type="CheckFailed",
                developer=DeveloperDiagnostic(summary="CheckFailed('report')"),
                agent_sentence="check 'x': 1 of 2 items failed",
                expected=True,
            )
        )
    )

    assert isinstance(reply.outcome, RecordedSyscallFailure)
    error = reply.outcome.error
    assert error.code == "visible_tool_call_failed"
    assert error.developer.summary == "CheckFailed('report')"
    assert (error.expected, error.agent_sentence) == (
        True,
        "check 'x': 1 of 2 items failed",
    )


@pytest.mark.anyio
async def test_a_reported_operation_failure_keeps_its_own_typed_error() -> None:
    """The mailbox reads what the Agent's own exception carries, not a summary."""

    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)
    operation_error = SyscallError(
        category=SyscallErrorCategory.VALIDATION,
        code=SyscallErrorCode("work_transition_invalid"),
        developer=DeveloperDiagnostic(summary="a ready work item cannot complete"),
        agent_sentence="a ready work item cannot complete",
        details={"allowed_triggers": ["start"]},
    )

    reply = await dispatcher(
        _tool_outcome_request(
            ToolRaised(
                exception_type="OperationFailed",
                developer=DeveloperDiagnostic(
                    summary="OperationFailed('a ready work item cannot complete')"
                ),
                operation_error=operation_error,
                agent_sentence=operation_error.agent_sentence,
            )
        )
    )

    assert isinstance(reply.outcome, RecordedSyscallFailure)
    assert reply.outcome.error == operation_error


@pytest.mark.anyio
async def test_a_reported_tool_outcome_is_not_redacted_against_itself() -> None:
    """INFO-SHOWN-004: a result is not its own secret.

    The tool-outcome boundary is the one syscall whose arguments are the value
    a call produced. Deriving replacements from them treats every string under
    a marker-named key -- a rendered call line named `signature`, here -- as a
    credential and replaces it in the Agent's own record of its own call. The
    sandbox already redacted this report against the real call's arguments.
    """

    access = _Access()
    dispatcher = _dispatcher(access, _Effect())
    returned = {
        "kind": "module",
        "tools": [
            {
                "name": "new_session",
                "signature": "await shell.new_session() -> ShellSessionHandle",
            }
        ],
        "text": "await shell.new_session() -> ShellSessionHandle",
    }

    reply = await dispatcher(_tool_outcome_request(ToolReturned(value=returned)))

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert reply.outcome.result.value == returned
    recorded = RecordSyscallSuccess.model_validate(access.commands[-1].data)
    assert recorded.result.value == returned
    assert recorded.visible_message_id is None
    assert recorded.visible_payload == {}


@pytest.mark.anyio
async def test_a_secret_argument_is_still_redacted_in_its_own_result() -> None:
    """INFO-SHOWN-004: the argument direction is what redaction is for."""

    access = _Access()
    effect = _Effect(
        outcome=RecordedSyscallSuccess(
            result=SyscallResult(value={"echoed": "plain-secret"})
        )
    )
    dispatcher = _dispatcher(access, effect)
    request = _request().model_copy(
        update={"arguments": {"secret_args": {"token": "plain-secret"}}}
    )

    reply = await dispatcher(request)

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert reply.outcome.result.value == {"echoed": "<secret:agent-input>"}


@pytest.mark.anyio
async def test_secret_args_are_redacted_even_when_field_name_is_not_sensitive() -> None:
    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)
    request = _request().model_copy(
        update={
            "arguments": {
                "secret_args": {"username": "plain-secret"},
            }
        }
    )

    reply = await dispatcher(request)

    _value_to_redact_1 = "plain-secret"
    assert _value_to_redact_1 not in repr(reply)
    request_record = RecordSyscallRequest.model_validate(access.commands[0].data)
    _value_to_redact_2 = "plain-secret"
    assert _value_to_redact_2 not in repr(request_record)


@pytest.mark.anyio
async def test_requested_operation_is_blocked_without_reexecuting_effect() -> None:
    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)
    request = _request()
    await _record_unmatched_request(access, request)

    reply = await dispatcher(request)

    assert isinstance(reply.outcome, RecordedSyscallOutcomeUnknown)


@pytest.mark.anyio
async def test_recorded_operation_rejects_identity_reuse_with_other_request() -> None:
    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)
    request = _request()
    await dispatcher(request)
    mismatched = request.model_copy(update={"name": SyscallName("tool.other")})

    with pytest.raises(ValueError, match="identity mismatch"):
        await dispatcher(mismatched)

    assert len(effect.calls) == 1


@pytest.mark.anyio
async def test_untrusted_effect_exception_is_recorded_as_outcome_unknown() -> None:
    access = _Access()
    effect = _Effect(error=RuntimeError("provider unavailable"))
    dispatcher = _dispatcher(access, effect)

    first = await dispatcher(_request())
    second = await dispatcher(_request())

    assert first == second
    assert isinstance(first.outcome, RecordedSyscallOutcomeUnknown)
    assert first.outcome.error.code == "effect_terminal_unavailable"
    # The Agent is told to check before retrying, under the tool's own name,
    # and never the provider's exception text.
    assert first.outcome.error.expected is True
    assert "answer" in first.outcome.error.agent_sentence
    assert "provider unavailable" not in first.outcome.error.agent_sentence
    assert len(effect.calls) == 1
    assert tuple(command.name for command in access.commands) == (
        RECORD_SYSCALL_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
        RECORD_SYSCALL_OUTCOME_UNKNOWN,
    )
    terminal = RecordSyscallOutcomeUnknown.model_validate(access.commands[-1].data)
    assert terminal.error == first.outcome.error


@pytest.mark.anyio
async def test_a_duplicate_inflight_request_keeps_the_effect_uncertain() -> None:
    @dataclass
    class _HangingEffect:
        async def execute(
            self,
            request: SyscallRequest,
            *,
            operation_id: OperationId,
            origin: OperationOrigin,
            step_id: StepId,
            deadline: LocalDeadline,
            step_index: int | None = None,
        ) -> RecordedSyscallOutcome:
            del request, operation_id, origin, step_id, deadline, step_index
            await anyio.sleep_forever()
            raise AssertionError("unreachable: the deadline must fire first")

    access = _Access()
    dispatcher = _dispatcher(access, _HangingEffect())
    # clock() is fixed at OccurredAt(1.0); a deadline_at of 1.0 leaves no
    # remaining time, so anyio.fail_after(0.0) fires at the effect's own
    # first checkpoint -- after the request/execution-started facts already
    # committed, exactly like a real dispatch-deadline race.
    request = _request().model_copy(update={"deadline_at": OccurredAt(1.0)})

    reply = await dispatcher(request)

    assert isinstance(reply.outcome, RecordedSyscallOutcomeUnknown)
    assert reply.outcome.error.code == "deadline_expired_after_dispatch"
    operation = access.state.operations.require(OperationId("operation-2"))
    assert operation.phase is OperationPhase.EXECUTING
    committed_before = tuple(command.name for command in access.commands)

    repeated = await dispatcher(request)
    assert isinstance(repeated.outcome, RecordedSyscallOutcomeUnknown)

    assert tuple(command.name for command in access.commands) == committed_before


@pytest.mark.anyio
async def test_adapter_not_started_timeout_is_durable_and_not_reexecuted() -> None:
    timeout_error = SyscallError(
        category=SyscallErrorCategory.TIMEOUT,
        code=SyscallErrorCode("adapter_deadline_before_effect"),
        developer=DeveloperDiagnostic(
            summary="Adapter deadline expired before effect dispatch"
        ),
        agent_sentence="Adapter deadline expired before effect dispatch",
        details={},
    )
    access = _Access()
    effect = _Effect(outcome=RecordedSyscallTimedOut(error=timeout_error))
    dispatcher = _dispatcher(access, effect)

    first = await dispatcher(_request())
    second = await dispatcher(_request())

    assert first == second
    assert isinstance(first.outcome, RecordedSyscallTimedOut)
    assert first.outcome.error == timeout_error
    assert len(effect.calls) == 1
    operation = access.state.operations.require(OperationId("operation-2"))
    assert operation.outcome is OperationOutcome.TIMED_OUT
    assert operation.phase is OperationPhase.SETTLED


def _posting_effect(*committed: MessageId) -> _Effect:
    return _Effect(
        outcome=RecordedSyscallSuccess(
            result=SyscallResult(
                value={"request_message_id": str(committed[0])},
                committed_message_ids=committed,
            )
        )
    )


@pytest.mark.anyio
async def test_committed_messages_survive_result_redaction() -> None:
    """Redaction rebuilds the result field by field and drops anything it does
    not name, so a Message the syscall committed would vanish on the way to the
    record. Secret arguments are present because redaction returns the original
    object untouched when there is nothing to replace.
    """

    committed = (MessageId("posted-1"), MessageId("posted-2"))
    access = _Access()
    effect = _posting_effect(*committed)
    dispatcher = _dispatcher(access, effect)
    request = _request().model_copy(
        update={"arguments": {"secret_args": {"token": "plain-secret"}}}
    )

    reply = await dispatcher(request)

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert reply.outcome.result.committed_message_ids == committed
    recorded = RecordSyscallSuccess.model_validate(access.commands[-1].data)
    assert recorded.result.committed_message_ids == committed


@pytest.mark.anyio
async def test_a_replayed_syscall_still_names_the_messages_it_committed() -> None:
    """The second dispatch does not re-execute; its answer is rebuilt from the
    recorded operation. The field has to survive that round trip too."""

    committed = (MessageId("posted-1"), MessageId("posted-2"))
    access = _Access()
    effect = _posting_effect(*committed)
    dispatcher = _dispatcher(access, effect)

    first = await dispatcher(_request())
    replayed = await dispatcher(_request())

    assert len(effect.calls) == 1
    assert replayed == first
    assert isinstance(replayed.outcome, RecordedSyscallSuccess)
    assert replayed.outcome.result.committed_message_ids == committed
    operation = access.state.operations.require(OperationId("operation-2"))
    assert operation.result is not None
    assert operation.result.committed_message_ids == committed


@pytest.mark.anyio
async def test_a_syscall_that_posts_nothing_records_an_empty_tuple() -> None:
    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)

    reply = await dispatcher(_request())

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert reply.outcome.result.committed_message_ids == ()
    operation = access.state.operations.require(OperationId("operation-2"))
    assert operation.result is not None
    assert operation.result.committed_message_ids == ()


def _captured_write(
    *, operation_id: str = "write-1", op_name: str = FILE_WRITE_OP_UNLINK
) -> CapturedFileWrite:
    return CapturedFileWrite(
        operation_id=OperationId(operation_id),
        op_name=op_name,
        path="/workdir/gone.txt",
        before_status=WriteContentCaptureStatus.CAPTURED,
        before_text="gone soon",
        after_status=WriteContentCaptureStatus.ABSENT,
        after_text=None,
    )


@pytest.mark.anyio
async def test_record_resolved_writes_lands_a_write_via_the_ordinary_syscall_shape() -> (
    None
):
    """An already-resolved write lands through the identical
    request/execution-started/success machinery a live syscall already uses,
    never through the executor -- the write already happened, there is
    nothing left to execute.
    """
    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)
    capture = _captured_write()

    await dispatcher.record_resolved_writes(
        step_id=StepId("step-1"),
        deadline_at=OccurredAt(30.0),
        writes=(capture,),
    )

    assert tuple(command.name for command in access.commands) == (
        RECORD_SYSCALL_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
        RECORD_SYSCALL_SUCCESS,
    )
    operation = access.state.operations.require(capture.operation_id)
    assert operation.phase is OperationPhase.SETTLED
    assert operation.outcome is OperationOutcome.SUCCEEDED
    assert operation.origin == StepOperationOrigin(step_id=StepId("step-1"))
    assert operation.request.arguments == captured_write_arguments(capture)
    success = RecordSyscallSuccess.model_validate(access.commands[-1].data)
    assert success.visible_name is None


@pytest.mark.anyio
async def test_record_resolved_writes_matches_the_once_per_step_argument_shape() -> (
    None
):
    """A capture landed early and the identical capture landed at the
    ordinary once-per-Step flush must record the identical argument shape --
    which path a given entry took must not be observable in what is
    recorded.
    """
    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)
    capture = _captured_write()

    await dispatcher.record_resolved_writes(
        step_id=StepId("step-1"),
        deadline_at=OccurredAt(30.0),
        writes=(capture,),
    )

    request_command = RecordSyscallRequest.model_validate(access.commands[0].data)
    assert request_command.request.arguments == captured_write_arguments(capture)
    assert request_command.request.name == capture.op_name
    assert request_command.request.tool_name is None
    assert request_command.request.invocation_key is None


@pytest.mark.anyio
async def test_record_resolved_writes_commits_multiple_writes_in_argument_order() -> (
    None
):
    """Carrying writes early never reorders committed Operations:
    each write's request/execution-started/success trio commits before the
    next write's, in the order `writes` names them.
    """
    access = _Access()
    effect = _Effect()
    dispatcher = _dispatcher(access, effect)
    first = _captured_write(operation_id="write-1")
    second = _captured_write(operation_id="write-2")

    await dispatcher.record_resolved_writes(
        step_id=StepId("step-1"),
        deadline_at=OccurredAt(30.0),
        writes=(first, second),
    )

    request_commands = [
        RecordSyscallRequest.model_validate(command.data)
        for command in access.commands
        if command.name == RECORD_SYSCALL_REQUEST
    ]
    assert [str(command.operation_id) for command in request_commands] == [
        "write-1",
        "write-2",
    ]
    assert tuple(command.name for command in access.commands) == (
        RECORD_SYSCALL_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
        RECORD_SYSCALL_SUCCESS,
        RECORD_SYSCALL_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
        RECORD_SYSCALL_SUCCESS,
    )


def test_a_work_refusal_keeps_its_code_and_details_and_states_its_sentence() -> None:
    """EXPFAIL-WORK-001: the Work guides read `code` and `details`; only the Agent
    sentence is new."""
    refusal = WorkRefusal(
        "decide_register_wait: only an ACTIVE WorkItem may register a wait; "
        "work_item_id='work-1' phase='ready'",
        agent_sentence='wait() needs a started WorkItem; "ship it" is ready.',
        phase=WorkPhase.READY,
        trigger="wait",
        allowed_triggers=("start",),
    )

    normalized = normalize_vfs_error(
        refusal, "TaskExecutionProvider", operation_id=OperationId("operation-4")
    )

    assert normalized.code == SyscallErrorCode("work_transition_invalid")
    assert normalized.details == {
        "phase": "ready",
        "trigger": "wait",
        "allowed_triggers": ["start"],
    }
    assert normalized.expected is True
    assert normalized.developer.summary == str(refusal)


def test_used_secret_mask_preserves_the_original_structured_refusal() -> None:
    refusal = WorkRefusal(
        "upstream rejected private credential",
        agent_sentence="The upstream rejected private credential.",
        phase=WorkPhase.READY,
        trigger="wait",
        allowed_triggers=("start",),
    )
    masked = SecretMaskedError(refusal, secret_mask(("private credential",)))
    original = normalize_vfs_error(
        refusal, "TestProvider", operation_id=OperationId("masked-operation")
    )
    normalized = normalize_vfs_error(
        masked, "TestProvider", operation_id=OperationId("masked-operation")
    )
    assert normalized.code == original.code
    assert normalized.category == original.category
    assert normalized.expected == original.expected
    assert normalized.details == original.details
    assert normalized.developer.summary == "upstream rejected ***"
    assert normalized.agent_sentence == "The upstream rejected ***."
    assert "private credential" not in str(masked)
    assert "private credential" not in repr(masked)


@pytest.mark.parametrize(
    "credential", ("category", "external", "kernel_operation_refused", "code")
)
def test_used_secret_text_cannot_rewrite_failure_schema_or_classification(
    credential: str,
) -> None:
    source = ValueError(f"upstream {credential} rejected")
    original = _normalized(source)
    normalized = _normalized(SecretMaskedError(source, secret_mask((credential,))))
    assert normalized.category is original.category
    assert normalized.code == original.code
    assert normalized.details == original.details
    assert normalized.expected == original.expected
    assert normalized.developer.summary == "upstream *** rejected"


@pytest.mark.parametrize(
    "credential", ("policy", "object_permission_required", "card-1", "requirements")
)
def test_used_secret_text_never_rewrites_canonical_pending_approval_identities(
    credential: str,
) -> None:
    source = PermissionRequiredError(
        requirements=(
            PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=InstanceId("actual-instance"),
                    context_id=ContextId("actual-target"),
                ),
                level=PermissionLevel.READ,
            ),
        ),
        request_message_ids=(MessageId("card-1"),),
    )
    original = _normalized(source)
    normalized = _normalized(SecretMaskedError(source, secret_mask((credential,))))
    assert normalized.category is original.category
    assert normalized.code == original.code
    assert normalized.details == original.details
    assert normalized.expected == original.expected


def test_used_secret_mask_preserves_nonsecret_public_text_exactly() -> None:
    source = ValueError("  unchanged public message\n")
    assert _normalized(
        SecretMaskedError(source, secret_mask(("category", "code", "card-1")))
    ) == _normalized(source)


def test_a_work_refusal_with_no_phase_still_states_itself() -> None:
    refusal = WorkRefusal("developer text", agent_sentence="One plain sentence.")

    normalized = normalize_vfs_error(
        refusal, "TaskExecutionProvider", operation_id=OperationId("operation-5")
    )

    assert normalized.code == SyscallErrorCode("kernel_operation_refused")
    assert (normalized.expected, normalized.agent_sentence) == (
        True,
        "One plain sentence.",
    )


def test_a_wait_refusal_states_itself_under_its_own_code() -> None:
    refusal = WorkWaitRefusal(
        "developer text",
        agent_sentence='resolve() refused for "ship it": it holds no wait.',
        phase=WorkPhase.ACTIVE,
    )

    normalized = normalize_vfs_error(
        refusal, "TaskExecutionProvider", operation_id=OperationId("operation-6")
    )

    assert normalized.code == SyscallErrorCode("work_wait_refused")
    assert normalized.details == {"adapter": "TaskExecutionProvider", "phase": "active"}
    assert normalized.expected is True


def test_a_work_invariant_that_states_no_sentence_stays_unexpected() -> None:
    normalized = normalize_vfs_error(
        WorkTransitionError("reduce_ref_added: ref already exists"),
        "TaskExecutionProvider",
        operation_id=OperationId("operation-7"),
    )

    assert normalized.expected is False
    assert normalized.agent_sentence == normalized.developer.summary


def _normalized(error: Exception) -> SyscallError:
    return normalize_vfs_error(
        error, "TestProvider", operation_id=OperationId("operation-8")
    )


async def test_a_denied_file_write_states_what_was_refused_and_whether_anyone_decided(
    tmp_path: Path,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    requirement = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path="/srv/perdura-outside/notes.txt",
        ),
        level=PermissionLevel.READ_WRITE,
    )
    executor = boundary.executor(
        "file.write", {}, operation_id=OperationId("file-write")
    )
    _apply_settings(boundary, approval=ApprovalPolicy.ON_REQUEST)
    async with boundary.coordinator.hold():
        with pytest.raises(PermissionRequiredError) as captured:
            await executor.require_permissions(
                (requirement,), reason="Write the held file"
            )
    askable = _normalized(captured.value)
    assert askable.code == SyscallErrorCode("object_permission_required")
    assert askable.expected is True
    assert askable.details["requirements"] == [requirement.model_dump(mode="json")]
    _apply_settings(boundary, approval=ApprovalPolicy.NEVER)
    before = boundary.state.communication.messages
    async with boundary.coordinator.hold():
        with pytest.raises(PermissionDeniedError) as denied:
            await executor.require_permissions(
                (requirement,), reason="Write the held file"
            )
    closed = _normalized(denied.value)
    assert closed.code == SyscallErrorCode("object_permission_denied")
    assert closed.expected is True
    assert closed.category is SyscallErrorCategory.POLICY
    assert isinstance(closed.details, dict)
    assert closed.details["requirements"] == [requirement.model_dump(mode="json")]
    assert "pending_approvals" not in closed.details
    assert boundary.state.communication.messages == before


async def test_a_denied_network_destination_states_the_host_and_port(
    tmp_path: Path,
) -> None:
    _, requirement, denial = await _native_network_refusal(
        tmp_path, approval=ApprovalPolicy.NEVER
    )
    closed_path = _normalized(denial)
    assert closed_path.code == SyscallErrorCode("object_permission_denied")
    assert closed_path.expected is True
    assert closed_path.category is SyscallErrorCategory.POLICY
    assert isinstance(closed_path.details, dict)
    assert closed_path.details["requirements"] == [requirement.model_dump(mode="json")]
    assert "pending_approvals" not in closed_path.details


def test_a_network_refusal_that_is_not_a_permission_decision_stays_unexpected() -> None:
    normalized = _normalized(NetworkEgressDenied("only HTTP(S) URLs are supported"))

    assert normalized.expected is False
    assert normalized.agent_sentence == normalized.developer.summary


@pytest.mark.anyio
async def test_a_long_text_result_is_stored_once_and_returned_whole(
    tmp_path: Path,
) -> None:
    text = "x" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    access = _Access()
    effect = _Effect(
        outcome=RecordedSyscallSuccess(
            result=SyscallResult(value={"stdout": text, "exit_code": 0})
        )
    )
    repository = FilesystemPythonValueRepository(tmp_path)
    dispatcher = _dispatcher(access, effect, value_repository=repository)

    reply = await dispatcher(_request())

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert reply.outcome.result.value == {"stdout": text, "exit_code": 0}
    assert effect.calls[0].arguments == {"question": "life"}
    recorded = RecordSyscallSuccess.model_validate(access.commands[-1].data)
    assert isinstance(recorded.result.value, dict)
    marker = parse_long_text_marker(recorded.result.value["stdout"])
    assert marker is not None
    assert repository.read_text(marker.long_text.ref) == text

    replay = await dispatcher(_request())

    assert replay == reply
    assert len(effect.calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name, arguments, expected",
    [
        (
            "workspace.secrets.store",
            {
                "name": "n",
                "secret_value": "s-3",  # pragma: allowlist secret
                "ticket_id": "7",
                "api_key": "k-plain",  # pragma: allowlist secret
            },
            {
                "name": "n",
                "secret_value": "<secret:agent-input>",
                "ticket_id": "7",
                "api_key": "k-plain",  # pragma: allowlist secret
            },
        ),
        (
            "shell.spawn",
            {"command": ["echo", "7"], "env": {"API": "s-2"}, "input": "s-4"},
            {
                "command": ["echo", "7"],
                "env": {"API": "s-2"},
                "input": "s-4",
            },
        ),
        (
            "probe",
            {
                "secret_args": {"token": "s-1"},  # pragma: allowlist secret
                "api_key": "k-plain",  # pragma: allowlist secret
            },
            {
                "secret_args": {
                    "token": "<secret:agent-input>"
                },  # pragma: allowlist secret
                "api_key": "k-plain",  # pragma: allowlist secret
            },
        ),
    ],
)
async def test_dispatch_records_only_declared_secret_values(
    name, arguments, expected
) -> None:
    registry = PluginRegistry()
    registry.register_handle_class(AgentHandle, declaring_module="agents")
    registry.register_tool(WorkspaceStoreSecretTool, module="workspace.secrets")
    registry.register_handle_class(ShellSessionHandle, declaring_module="shell")
    access = _Access()
    effect = _Effect(
        outcome=RecordedSyscallSuccess(result=SyscallResult(value=arguments))
    )
    dispatcher = _dispatcher(
        access, effect, secret_parameters=registry.resolve_syscall_secret_parameters
    )
    request = _request().model_copy(
        update={"name": SyscallName(name), "arguments": arguments}
    )
    reply = await dispatcher(request)
    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert reply.outcome.result.value == expected
    operation = access.state.operations.require(request.operation_id)
    assert operation.request.arguments == expected
    assert operation.result.value == expected


def test_only_the_typed_unpublished_source_refusal_is_policy():
    typed = normalize_vfs_error(
        UnpublishedHostStorageError(
            13,
            "Host storage is not published to Agent file I/O",
            "/internal/unpublished.txt",
        ),
        "python-file-io",
        operation_id=OperationId("file-read"),
    )
    assert typed.category is SyscallErrorCategory.POLICY
    assert typed.code == "file_source_unpublished"
    assert "/internal/unpublished.txt" not in typed.model_dump_json()
    assert isinstance(typed.details, dict)
    assert "requestable_permissions" not in typed.details
    assert "pending_approvals" not in typed.details
    unrelated = normalize_vfs_error(
        PermissionError("Unrelated adapter rejection"),
        "another-adapter",
        operation_id=OperationId("unrelated"),
    )
    assert unrelated.category is SyscallErrorCategory.EXTERNAL
    assert unrelated.code == "kernel_operation_refused"


def _creation_effect() -> _Effect:
    return _Effect(
        outcome=RecordedSyscallSuccess(
            result=SyscallResult(
                value={"context_id": "child-context", "operation_id": "operation-2"}
            )
        )
    )


def _install_creator_step(access: _Access) -> None:
    source = long_context(runs=1, steps_per_run=1, messages_per_run=0).state.steps[0]
    access.state = access.state.model_copy(
        update={
            "steps": (
                source.model_copy(
                    update={
                        "context_id": ContextId("job-1"),
                        "run_id": RunId("task-1"),
                        "step_id": StepId("step-1"),
                    }
                ),
            )
        }
    )


class _AnyEffect:
    def __init__(self) -> None:
        self.calls: list[OperationId] = []

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallSuccess:
        del request, origin, step_id, deadline, step_index
        self.calls.append(operation_id)
        return RecordedSyscallSuccess(
            result=SyscallResult(
                value={
                    "context_id": "child-context",
                    "operation_id": str(operation_id),
                }
            )
        )


class _BlockBeforeUse:
    name = "block-before-use"

    def __init__(self) -> None:
        self.entered = anyio.Event()
        self.release = anyio.Event()

    async def run(self, hook_input: object) -> HookResult:
        del hook_input
        self.entered.set()
        await self.release.wait()
        return HookResult()


class _RevokeWhilePreparing:
    name = "revoke-while-preparing"

    def __init__(self, access: _Access) -> None:
        self._access = access

    async def run(self, hook_input: object) -> HookResult:
        del hook_input
        record = self._access.state.record.model_copy(
            update={
                "paused": True,
                "permission_goal_epoch": self._access.state.record.permission_goal_epoch
                + 1,
            }
        )
        self._access.state = self._access.state.model_copy(update={"record": record})
        return HookResult()


class _RefuseBeforeUse:
    name = "refuse-before-use"

    async def run(self, hook_input: object) -> HookResult:
        del hook_input
        return HookResult(
            refusal=HookRefusal(
                code=SyscallErrorCode("effect_not_authorized"),
                summary="The current source cannot start this effect",
            )
        )


class _OverlappingAccess(_Access):
    """Let both dispatchers reach the execution append before either applies it."""

    def __init__(self) -> None:
        super().__init__()
        self.both_claiming = anyio.Event()
        self.release_claim = anyio.Event()
        self._execution_arrivals = 0

    async def submit(self, context_id, command, *, deadline):
        if command.name == RECORD_SYSCALL_EXECUTION_STARTED:
            self._execution_arrivals += 1
            if self._execution_arrivals == 2:
                self.both_claiming.set()
            await self.release_claim.wait()
        return await super().submit(context_id, command, deadline=deadline)


@pytest.mark.anyio
async def test_overlapping_dispatchers_enter_one_provider() -> None:
    access = _OverlappingAccess()
    _install_creator_step(access)
    effect = _creation_effect()
    first = _dispatcher(access, effect)
    second = _dispatcher(access, effect)
    request = _context_create_request()
    replies: list[SandboxSyscallReply | EffectBarrierRefused] = []

    async def enter(dispatcher: RecordedSandboxSyscallDispatcher) -> None:
        try:
            replies.append(await dispatcher(request))
        except EffectBarrierRefused as refused:
            replies.append(refused)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(enter, first)
        tasks.start_soon(enter, second)
        await access.both_claiming.wait()
        access.release_claim.set()

    assert len(effect.calls) == 1
    assert len(replies) == 2
    successes = [
        reply
        for reply in replies
        if isinstance(reply, SandboxSyscallReply)
        and isinstance(reply.outcome, RecordedSyscallSuccess)
    ]
    assert len(successes) == 1
    operation = access.state.operations.require(request.operation_id)
    assert operation.phase is OperationPhase.EXECUTING


@pytest.mark.anyio
async def test_two_dispatchers_cannot_both_enter_one_provider() -> None:
    access = _Access()
    _install_creator_step(access)
    effect = _creation_effect()
    first = _dispatcher(access, effect)
    second = _dispatcher(access, effect)
    request = _context_create_request()

    original = await first(request)
    replay = await first(request)
    other = await second(request)

    assert isinstance(original.outcome, RecordedSyscallSuccess)
    assert replay.outcome == original.outcome
    assert isinstance(other.outcome, RecordedSyscallOutcomeUnknown)
    assert len(effect.calls) == 1
    operation = access.state.operations.require(request.operation_id)
    assert operation.phase is OperationPhase.EXECUTING
    assert [command.name for command in access.commands] == [
        RECORD_SYSCALL_REQUEST,
        RECORD_SYSCALL_EXECUTION_STARTED,
    ]


@pytest.mark.anyio
async def test_a_child_task_cannot_inherit_an_effect_claim() -> None:
    access = _Access()
    _install_creator_step(access)
    effect = _creation_effect()
    dispatch = _dispatcher(access, effect)
    request = _context_create_request()
    original = await dispatch(request)
    child_reply = None

    async def child() -> None:
        nonlocal child_reply
        child_reply = await dispatch(request)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(child)

    assert isinstance(original.outcome, RecordedSyscallSuccess)
    assert child_reply is not None
    assert isinstance(child_reply.outcome, RecordedSyscallOutcomeUnknown)
    replay = await dispatch(request)
    assert replay.outcome == original.outcome
    assert len(effect.calls) == 1


@pytest.mark.anyio
async def test_a_creation_cancelled_before_use_has_not_started_and_runs_once_later() -> (
    None
):
    access = _Access()
    _install_creator_step(access)
    effect = _AnyEffect()
    gate = _BlockBeforeUse()
    hooks = RuntimeHookRegistry()
    hooks.register_hook(
        HookPhase.TOOL_PRE_USE,
        gate,
        tool_names=frozenset({"create"}),
        owner="test",
    )
    plain = _dispatcher(access, effect)
    gated = _dispatcher(access, effect, hook_registry=hooks)
    started = _context_create_request()
    blocked = started.model_copy(update={"operation_id": OperationId("operation-3")})

    await plain(started)

    async def blocked_call() -> None:
        await gated(blocked)

    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(blocked_call)
            await gate.entered.wait()
            scope.cancel()

    assert (
        access.state.operations.require(blocked.operation_id).phase
        is OperationPhase.REQUEST_COMMITTED
    )
    gate.release.set()
    later = await gated(blocked)
    assert isinstance(later.outcome, RecordedSyscallSuccess)
    other = await plain(blocked)
    assert isinstance(other.outcome, RecordedSyscallOutcomeUnknown)
    assert effect.calls == [OperationId("operation-2"), OperationId("operation-3")]


@dataclass
class _Preparation:
    """What a creation's provider saw while its permissions were checked."""

    access: _Access
    release: anyio.Event = field(default_factory=anyio.Event)
    waiting: int = 0
    both_waiting: anyio.Event = field(default_factory=anyio.Event)
    phases_while_waiting: list[OperationPhase] = field(default_factory=list)
    entered: list[OperationId] = field(default_factory=list)


class _CreationWaitingForPermission(BoundVfsSyscallExecutor):
    """A VFS-bound creation that waits for its permissions, then enters."""

    preparation: _Preparation

    def __init__(self, preparation: _Preparation) -> None:
        object.__setattr__(self, "preparation", preparation)

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallSuccess:
        del request, origin, step_id, deadline, step_index
        seen = self.preparation
        seen.phases_while_waiting.append(
            seen.access.state.operations.require(operation_id).phase
        )
        seen.waiting += 1
        if seen.waiting == 2:
            seen.both_waiting.set()
        await seen.release.wait()
        barrier = current_effect_barrier()
        assert barrier is not None
        await barrier()
        seen.entered.append(operation_id)
        return RecordedSyscallSuccess(
            result=SyscallResult(
                value={"context_id": "child-context", "operation_id": str(operation_id)}
            )
        )


@pytest.mark.anyio
async def test_a_creation_waiting_for_permission_has_not_started() -> None:
    access = _Access()
    _install_creator_step(access)
    preparation = _Preparation(access)
    first = _dispatcher(access, _CreationWaitingForPermission(preparation))
    duplicate = _dispatcher(access, _CreationWaitingForPermission(preparation))
    request = _context_create_request()
    replies: list[SandboxSyscallReply] = []

    async def deliver(dispatcher: RecordedSandboxSyscallDispatcher) -> None:
        replies.append(await dispatcher(request))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(deliver, first)
        tasks.start_soon(deliver, duplicate)
        await preparation.both_waiting.wait()
        assert (
            access.state.operations.require(request.operation_id).phase
            is OperationPhase.REQUEST_COMMITTED
        )
        preparation.release.set()

    assert preparation.phases_while_waiting == [
        OperationPhase.REQUEST_COMMITTED,
        OperationPhase.REQUEST_COMMITTED,
    ]
    # Both deliveries waited before the effect; only one created the Context.
    assert preparation.entered == [request.operation_id]
    successes = [
        reply for reply in replies if isinstance(reply.outcome, RecordedSyscallSuccess)
    ]
    assert len(successes) == 1
    assert len(replies) == 2
    assert (
        access.state.operations.require(request.operation_id).phase
        is OperationPhase.EXECUTING
    )


@pytest.mark.anyio
async def test_a_started_call_whose_wait_ended_is_not_told_it_was_cancelled() -> None:
    access = _Access()
    deferred = PermissionWaitDeferredError(
        (), refusal="The wait for this authorization ended before a decision."
    )
    effect = _Effect(
        outcome=RecordedSyscallCancelled(
            error=cancelled_authorization_error(
                deferred, operation_id=OperationId("operation-2"), call="answer"
            )
        )
    )

    reply = await _dispatcher(access, effect)(_request())

    assert isinstance(reply.outcome, RecordedSyscallOutcomeUnknown)
    assert reply.outcome.error.code != AUTHORIZATION_WAIT_DEFERRED
    assert reply.outcome.error.code == "authorization_wait_ended_after_effect_started"
    operation = access.state.operations.require(OperationId("operation-2"))
    assert operation.outcome is OperationOutcome.OUTCOME_UNKNOWN


@pytest.mark.anyio
async def test_refusal_before_use_clears_the_claim_and_does_not_enter() -> None:
    access = _Access()
    _install_creator_step(access)
    effect = _creation_effect()
    hooks = RuntimeHookRegistry()
    hooks.register_hook(
        HookPhase.TOOL_PRE_USE,
        _RefuseBeforeUse(),
        tool_names=frozenset({"create"}),
        owner="test",
    )
    dispatch = _dispatcher(access, effect, hook_registry=hooks)
    request = _context_create_request()

    refused = await dispatch(request)
    again = await dispatch(request)

    assert effect.calls == []
    assert isinstance(refused.outcome, RecordedSyscallFailure)
    assert again.outcome == refused.outcome
    operation = access.state.operations.require(request.operation_id)
    assert operation.phase is OperationPhase.SETTLED


@pytest.mark.anyio
async def test_terminal_revocation_while_preparation_is_blocked_does_not_enter() -> (
    None
):
    access = _Access()
    _install_creator_step(access)
    effect = _creation_effect()
    hooks = RuntimeHookRegistry()
    hooks.register_hook(
        HookPhase.TOOL_PRE_USE,
        _RevokeWhilePreparing(access),
        tool_names=frozenset({"create"}),
        owner="test",
    )
    dispatch = _dispatcher(access, effect, hook_registry=hooks)

    reply = await dispatch(_context_create_request())

    assert effect.calls == []
    assert isinstance(reply.outcome, RecordedSyscallOutcomeUnknown)
    assert access.state.record.paused is True


@pytest.mark.anyio
async def test_a_deadline_after_dispatch_names_its_call_with_masked_arguments() -> None:
    @dataclass
    class _Hanging:
        async def execute(self, *_args: object, **_kwargs: object) -> object:
            await anyio.sleep_forever()
            raise AssertionError("unreachable: the deadline must fire first")

    dispatcher = _dispatcher(
        _Access(), _Hanging(), secret_parameters=lambda _: ("token",)
    )
    request = _request().model_copy(
        update={
            "deadline_at": OccurredAt(1.0),
            "arguments": {"to": "Carol", "token": "plain-secret"},
        }
    )

    reply = await dispatcher(request)

    assert isinstance(reply.outcome, RecordedSyscallOutcomeUnknown)
    sentence = reply.outcome.error.agent_sentence
    assert "answer" in sentence and "to='Carol'" in sentence
    assert "plain-secret" not in repr(reply)
