from __future__ import annotations

import pytest
from helpers.compound_context_facts import observations
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.tool.handle_ready import (
    ContextGoalIdentity,
    HandleReady,
    ShellInvocationExecutionBoundary,
    ShellInvocationExecutionKind,
    ShellInvocationIdentity,
)
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.handle_ready import handle_ready_message_definition
from perdura.kernel.operation.handle_terminal_command import terminal_syscall_command
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_CANCELLED,
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RECORD_SYSCALL_SUCCESS,
    RECORD_SYSCALL_TIMED_OUT,
    RecordSyscallCancelled,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallOutcomeUnknown,
    RecordSyscallRequest,
    RecordSyscallSuccess,
    RecordSyscallTimedOut,
    decide_record_request,
)
from perdura.kernel.syscall.definitions import (
    SyscallCommandDependencies,
    syscall_command_definitions,
    syscall_message_definitions,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_AUTHORIZATION_NOTED,
    SYSCALL_CANCELLED,
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_FAILED,
    SYSCALL_OUTCOME_UNKNOWN,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SYSCALL_TIMED_OUT,
    reduce_syscall_message,
)
from perdura.kernel.syscall.step_decision_command import RecordStepDecisionRequest
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
    StepId,
)
from pydantic import BaseModel, ConfigDict


class _VisibleSuccess(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    result: SyscallResult


def _select_state(state: BaseModel) -> OperationState:
    return OperationState.model_validate(state.model_dump(mode="python"))


def _active_step(
    command: RecordSyscallRequest | RecordStepDecisionRequest, state: BaseModel
) -> bool:
    del command, state
    return True


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    return reduce_syscall_message(state, message)


def _visible_reducer(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _message_definitions():
    registry = MessageDefinitionRegistry()
    registry.register(handle_ready_message_definition(_visible_reducer))
    registry.register(
        MessageDefinition(
            name=parse_message_name("plugin.shell.tool_result"),
            scope=MessageScope.CONTEXT,
            payload=_VisibleSuccess,
            schema_version=SchemaVersion(1),
            reducer=_visible_reducer,
        )
    )
    registry.close()
    effective, _installer = compose_effective_message_definition_registry(registry)
    return effective


def test_message_definitions_cover_the_complete_operation_lifecycle() -> None:
    definitions = syscall_message_definitions(_reduce)

    assert tuple(definition.name for definition in definitions) == (
        SYSCALL_REQUESTED,
        SYSCALL_AUTHORIZATION_NOTED,
        SYSCALL_EXECUTION_STARTED,
        SYSCALL_SUCCEEDED,
        SYSCALL_FAILED,
        SYSCALL_OUTCOME_UNKNOWN,
        SYSCALL_TIMED_OUT,
        SYSCALL_CANCELLED,
    )
    assert all(definition.scope is MessageScope.CONTEXT for definition in definitions)
    assert all(not hasattr(definition, "transform") for definition in definitions)


def test_command_definitions_close_and_emit_one_exact_fact_each() -> None:
    definitions = syscall_command_definitions(
        SyscallCommandDependencies(
            state_selector=_select_state,
            active_origin_validator=_active_step,
            visible_plugin_validator=lambda name, run_id, state: True,
            message_definitions=_message_definitions(),
            terminal_settlement_planner=lambda state, batch: (),
            terminal_settlement_message_names=frozenset(),
        )
    )
    registry = CommandDefinitionRegistry()
    for definition in definitions:
        registry.register(definition)
    registry.close()

    request_definition = definitions[0]
    messages = request_definition.decision(
        RecordSyscallRequest(
            host_handle_source_operation_id=None,
            operation_id=OperationId("operation-1"),
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            origin=StepOperationOrigin(step_id=StepId("step-1")),
            request=SyscallRequest(
                name=SyscallName("shell.execute"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            message_id=MessageId("request-message"),
            occurred_at=OccurredAt(1.0),
            deadline_at=OccurredAt(30.0),
        ),
        OperationState(),
    )

    assert registry.is_closed
    assert len(messages) == 1
    assert messages[0].meta.name == SYSCALL_REQUESTED


def test_terminal_command_atomically_emits_internal_and_registered_visible() -> None:
    dependencies = SyscallCommandDependencies(
        state_selector=_select_state,
        active_origin_validator=_active_step,
        visible_plugin_validator=lambda name, run_id, state: True,
        message_definitions=_message_definitions(),
        terminal_settlement_planner=lambda state, batch: (),
        terminal_settlement_message_names=frozenset(),
    )
    registry = CommandDefinitionRegistry()
    for definition in syscall_command_definitions(dependencies):
        registry.register(definition)
    registry.close()
    request = RecordSyscallRequest(
        host_handle_source_operation_id=None,
        operation_id=OperationId("operation-1"),
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        origin=StepOperationOrigin(step_id=StepId("step-1")),
        request=SyscallRequest(
            name=SyscallName("shell.execute"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        message_id=MessageId("request-message"),
        occurred_at=OccurredAt(1.0),
        deadline_at=OccurredAt(30.0),
    )
    request_message = decide_record_request(
        request,
        origin_is_active=True,
    )[0]
    state = reduce_syscall_message(OperationState(), request_message)
    execution_message = registry.decide(
        Command(
            command_id=CommandId("execution-command"),
            name=RECORD_SYSCALL_EXECUTION_STARTED,
            data=RecordSyscallExecutionStarted(
                operation_id=OperationId("operation-1"),
                message_id=MessageId("execution-message"),
                occurred_at=OccurredAt(1.5),
            ),
        ),
        state,
    )[0]
    executing_state = reduce_syscall_message(state, execution_message)
    result = SyscallResult(value={"exit_code": 0})
    messages = registry.decide(
        Command(
            command_id=CommandId("success-command"),
            name=RECORD_SYSCALL_SUCCESS,
            data=RecordSyscallSuccess(
                operation_id=OperationId("operation-1"),
                result=result,
                message_id=MessageId("success-message"),
                occurred_at=OccurredAt(2.0),
                visible_name=parse_message_name("plugin.shell.tool_result"),
                visible_schema_version=SchemaVersion(1),
                visible_message_id=MessageId("visible-message"),
                visible_payload={
                    "operation_id": "operation-1",
                    "result": result.model_dump(mode="json"),
                },
            ),
        ),
        executing_state,
    )

    internal, visible = messages
    reduced = reduce_syscall_message(executing_state, internal)
    assert visible.meta.caused_by == internal.meta.id
    assert _visible_reducer(reduced, visible) == reduced


def _terminal_error() -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("terminal_failure"),
        developer=DeveloperDiagnostic(summary="Terminal failure"),
        agent_sentence="Terminal failure",
        details={},
    )


def _handle_ready(status: OperationOutcome) -> HandleReady:
    return HandleReady(
        operation_id=OperationId("operation-1"),
        context_id=ContextId("context-1"),
        owner_run_id=RunId("run-1"),
        identity=ShellInvocationIdentity(
            invocation_id="shell-job-1",
            session_id="shell-session-1",
            command=("true",),
            execution_kind=ShellInvocationExecutionKind.PERSISTENT_SESSION,
            execution_boundary=ShellInvocationExecutionBoundary.TASK_SANDBOX,
        ),
        operation="shell.invocation",
        status=status,
        error_summary=None
        if status is OperationOutcome.SUCCEEDED
        else "Terminal failure",
    )


@pytest.mark.parametrize(
    ("command_name", "command_type", "status", "internal_name"),
    (
        (
            RECORD_SYSCALL_FAILURE,
            RecordSyscallFailure,
            OperationOutcome.FAILED,
            SYSCALL_FAILED,
        ),
        (
            RECORD_SYSCALL_CANCELLED,
            RecordSyscallCancelled,
            OperationOutcome.CANCELLED,
            SYSCALL_CANCELLED,
        ),
        (
            RECORD_SYSCALL_TIMED_OUT,
            RecordSyscallTimedOut,
            OperationOutcome.TIMED_OUT,
            SYSCALL_TIMED_OUT,
        ),
        (
            RECORD_SYSCALL_OUTCOME_UNKNOWN,
            RecordSyscallOutcomeUnknown,
            OperationOutcome.OUTCOME_UNKNOWN,
            SYSCALL_OUTCOME_UNKNOWN,
        ),
    ),
)
def test_every_non_success_terminal_atomically_emits_matching_handle_ready(
    command_name,
    command_type,
    status: OperationOutcome,
    internal_name,
) -> None:
    dependencies = SyscallCommandDependencies(
        state_selector=_select_state,
        active_origin_validator=_active_step,
        visible_plugin_validator=lambda name, run_id, state: True,
        message_definitions=_message_definitions(),
        terminal_settlement_planner=lambda state, batch: (),
        terminal_settlement_message_names=frozenset(),
    )
    registry = CommandDefinitionRegistry()
    for definition in syscall_command_definitions(dependencies):
        registry.register(definition)
    registry.close()
    request_message = decide_record_request(
        RecordSyscallRequest(
            host_handle_source_operation_id=None,
            operation_id=OperationId("operation-1"),
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            origin=StepOperationOrigin(step_id=StepId("step-1")),
            request=SyscallRequest(
                name=SyscallName("shell.invocation"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={
                    "identity": {
                        "kind": "shell_invocation",
                        "invocation_id": "shell-job-1",
                        "session_id": "shell-session-1",
                        "command": ["true"],
                        "execution_kind": "persistent_session",
                        "execution_boundary": "task_sandbox",
                    }
                },
            ),
            message_id=MessageId("request-message"),
            occurred_at=OccurredAt(1.0),
            deadline_at=OccurredAt(30.0),
        ),
        origin_is_active=True,
    )[0]
    requested = reduce_syscall_message(OperationState(), request_message)
    execution_message = registry.decide(
        Command(
            command_id=CommandId("execution-command"),
            name=RECORD_SYSCALL_EXECUTION_STARTED,
            data=RecordSyscallExecutionStarted(
                operation_id=OperationId("operation-1"),
                message_id=MessageId("execution-message"),
                occurred_at=OccurredAt(1.5),
            ),
        ),
        requested,
    )[0]
    executing = reduce_syscall_message(requested, execution_message)
    ready = _handle_ready(status)
    batch = registry.decide(
        Command(
            command_id=CommandId(f"{status.value}-command"),
            name=command_name,
            data=command_type(
                operation_id=OperationId("operation-1"),
                error=_terminal_error(),
                message_id=MessageId(f"{status.value}-message"),
                occurred_at=OccurredAt(2.0),
                visible_name=parse_message_name("handle.ready"),
                visible_schema_version=SchemaVersion(1),
                visible_message_id=MessageId(f"{status.value}-ready"),
                visible_payload=ready.model_dump(mode="json"),
            ),
        ),
        executing,
    )

    internal, visible = observations(batch)
    assert internal.meta.name == internal_name
    assert visible.meta.caused_by == internal.meta.id
    assert visible.data == ready


def test_context_goal_readiness_carries_the_identity_created_by_admission() -> None:
    """The target Run identity does not exist in agents.create's request args."""

    dependencies = SyscallCommandDependencies(
        state_selector=_select_state,
        active_origin_validator=_active_step,
        visible_plugin_validator=lambda name, run_id, state: True,
        message_definitions=_message_definitions(),
        terminal_settlement_planner=lambda state, batch: (),
        terminal_settlement_message_names=frozenset(),
    )
    registry = CommandDefinitionRegistry()
    for definition in syscall_command_definitions(dependencies):
        registry.register(definition)
    registry.close()

    request = RecordSyscallRequest(
        host_handle_source_operation_id=None,
        operation_id=OperationId("context-run-operation"),
        context_id=ContextId("source-context"),
        run_id=RunId("source-run"),
        origin=StepOperationOrigin(step_id=StepId("source-step")),
        request=SyscallRequest(
            name=SyscallName("agents.create"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"goal": "Return a result"},
        ),
        message_id=MessageId("context-run-requested"),
        occurred_at=OccurredAt(1.0),
        deadline_at=OccurredAt(30.0),
    )
    requested = reduce_syscall_message(
        OperationState(),
        decide_record_request(request, origin_is_active=True)[0],
    )
    executing = reduce_syscall_message(
        requested,
        registry.decide(
            Command(
                command_id=CommandId("context-run-started"),
                name=RECORD_SYSCALL_EXECUTION_STARTED,
                data=RecordSyscallExecutionStarted(
                    operation_id=request.operation_id,
                    message_id=MessageId("context-run-execution-started"),
                    occurred_at=OccurredAt(1.5),
                ),
            ),
            requested,
        )[0],
    )
    ready = HandleReady(
        operation_id=request.operation_id,
        context_id=request.context_id,
        owner_run_id=request.run_id,
        identity=ContextGoalIdentity(
            context_id=ContextId("child-context"),
        ),
        operation="agents.create",
        status=OperationOutcome.SUCCEEDED,
    )

    internal, visible = registry.decide(
        Command(
            command_id=CommandId("context-run-terminal"),
            name=RECORD_SYSCALL_SUCCESS,
            data=RecordSyscallSuccess(
                operation_id=request.operation_id,
                result=SyscallResult(value={"output": "done"}),
                message_id=MessageId("context-run-succeeded"),
                occurred_at=OccurredAt(2.0),
                visible_name=parse_message_name("handle.ready"),
                visible_schema_version=SchemaVersion(1),
                visible_message_id=MessageId("context-run-ready"),
                visible_payload=ready.model_dump(mode="json"),
            ),
        ),
        executing,
    )

    assert internal.meta.name == SYSCALL_SUCCEEDED
    assert visible.data == ready


@pytest.mark.parametrize(
    "status",
    [
        outcome
        for outcome in OperationOutcome
        if outcome is not OperationOutcome.SUCCEEDED
    ],
)
def test_a_result_paired_with_another_outcome_is_refused(
    status: OperationOutcome,
) -> None:
    with pytest.raises(ValueError):
        terminal_syscall_command(
            operation_id=OperationId("operation-1"),
            status=status,
            terminal_payload=SyscallResult(value={"exit_code": 2}),
            ready=None,
            command_id=CommandId("mixed-terminal"),
            occurred_at=OccurredAt(2.0),
        )


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (OperationOutcome.SUCCEEDED, SyscallResult(value={"exit_code": 1})),
        (OperationOutcome.FAILED, _terminal_error()),
    ],
)
def test_a_readiness_that_states_another_outcome_is_refused(
    status: OperationOutcome, payload: SyscallResult | SyscallError
) -> None:
    other = (
        OperationOutcome.FAILED
        if status is OperationOutcome.SUCCEEDED
        else OperationOutcome.SUCCEEDED
    )
    with pytest.raises(ValueError):
        terminal_syscall_command(
            operation_id=OperationId("operation-1"),
            status=status,
            terminal_payload=payload,
            ready=_handle_ready(other),
            command_id=CommandId("disagreeing-ready"),
            occurred_at=OccurredAt(2.0),
        )
