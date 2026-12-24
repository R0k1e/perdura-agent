from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.python_values import InMemoryPythonValueRepository
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    OperationOrigin,
    RecordedSyscallSuccess,
    SandboxSyscallRequest,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    RecordedSandboxSyscallDispatcher,
    step_operation_origin,
)
from perdura.kernel.context.current_state import (
    plan_context_state_commit,
    plan_initial_context_state,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import AppendReceipt, MessageLog
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    RecordSyscallSuccess,
    decide_record_execution_started,
    decide_record_request,
    decide_record_success,
)
from perdura.kernel.syscall.definitions import syscall_message_definitions
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)

_CONTEXT_ID = ContextId("context-mcp-secret-recording")
_RUN_ID = RunId("run-mcp-secret-recording")


@dataclass
class _MessageLogAccess:
    log: MessageLog
    state: ContextState = field(default_factory=lambda: _initial_state())

    async def load_history(self, context_id: ContextId) -> None:
        """This Context always holds its history."""

    def resident_state(self, context_id: ContextId) -> ContextState:
        assert context_id == _CONTEXT_ID
        return self.state

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        assert context_id == _CONTEXT_ID
        if command.name == RECORD_SYSCALL_REQUEST:
            messages = decide_record_request(
                RecordSyscallRequest.model_validate(command.data),
                origin_is_active=True,
            )
        elif command.name == RECORD_SYSCALL_SUCCESS:
            messages = decide_record_success(
                RecordSyscallSuccess.model_validate(command.data),
                self.state.operations,
            )
        elif command.name == RECORD_SYSCALL_EXECUTION_STARTED:
            messages = decide_record_execution_started(
                RecordSyscallExecutionStarted.model_validate(command.data),
                self.state.operations,
            )
        else:
            raise AssertionError(f"unexpected command: {command.name}")
        operations = self.state.operations
        for message in messages:
            operations = reduce_syscall_message(operations, message)
        resulting_position = LogPosition(self.state.log_position + len(messages))
        resulting_state = self.state.model_copy(
            update={
                "operations": operations,
                "log_position": resulting_position,
            }
        )
        receipt = await self.log.commit_batch(
            command_id=command.command_id,
            command_name=command.name,
            command_fingerprint=CommandFingerprint("a" * 64),
            messages=messages,
            state_plan=plan_context_state_commit(
                self.state,
                resulting_state,
                resulting_position=resulting_position,
                owner_id=self.log.owner_id,
            ),
        )
        self.state = resulting_state
        return receipt


def _initial_state() -> ContextState:
    return ContextState(
        record=ContextRecord(
            context_id=_CONTEXT_ID,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="MCP recording",
            instructions="Keep runtime credentials out of the durable log",
            opened_message_id=MessageId("context-opened"),
        ),
    )


@dataclass(frozen=True)
class _MCPConnectEffect:
    plaintext_secret: str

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
        del deadline, origin, step_index
        assert request.name == "mcp.connect"
        assert request.arguments == {"connect_id": "release"}
        assert operation_id == OperationId("mcp-connect-1")
        assert step_id == StepId("step-1")
        assert self.plaintext_secret
        return RecordedSyscallSuccess(
            result=SyscallResult(value={"session_id": "opaque-session-1"})
        )


def _message_definitions() -> EffectiveMessageDefinitionRegistry:
    bootstrap = MessageDefinitionRegistry()
    for definition in syscall_message_definitions(reduce_syscall_message):
        bootstrap.register(definition)
    bootstrap.close()
    definitions, _installer = compose_effective_message_definition_registry(bootstrap)
    return definitions


@pytest.mark.anyio
async def test_mcp_connect_recording_never_commits_runtime_secret(
    tmp_path: Path,
) -> None:
    secret = "plaintext-mcp-secret"  # pragma: allowlist secret
    initial_state = _initial_state()
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "context.db",
        definitions=_message_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(_CONTEXT_ID)),
        initial_plan=plan_initial_context_state(initial_state),
    )
    try:
        access = _MessageLogAccess(log)
        dispatcher = RecordedSandboxSyscallDispatcher(
            approval_grants=HostApprovalGrants(),
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            access=access,
            executor=_MCPConnectEffect(secret),
            argument_normalizer=IdentitySandboxSyscallArgumentNormalizer(),
            visible_tool_owner=lambda tool_name: None,
            result_authority=lambda _tool_name: MessageAuthority.RUNTIME,
            hook_registry=RuntimeHookRegistry(),
            clock=lambda: OccurredAt(1.0),
            origin_resolver=step_operation_origin,
            value_repository=InMemoryPythonValueRepository(),
        )
        await dispatcher(
            SandboxSyscallRequest(
                operation_id=OperationId("mcp-connect-1"),
                step_id=StepId("step-1"),
                deadline_at=OccurredAt(30.0),
                name=SyscallName("mcp.connect"),
                tool_name=None,
                arguments={"connect_id": "release"},
            )
        )
        committed = await log.read_after(LogPosition(0), limit=10)
        serialized = json.dumps(
            [message.model_dump(mode="json") for _, _, message in committed],
            sort_keys=True,
        )
    finally:
        await log.close()

    assert secret not in serialized
    assert "opaque-session-1" in serialized
