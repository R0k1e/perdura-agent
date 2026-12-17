"""EXPFAIL-READERS-001: the `handle.ready` row reads the Agent sentence.

An asynchronous Handle that ends in an error notifies its owner with the error's
one-sentence summary. That notice is an Agent-visible reader of the failure, so
it carries the sentence the producer stated -- and, for a failure that stated
none, exactly the text it always carried.
"""

from __future__ import annotations

import pytest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.syscall import (
    EventOperationOrigin,
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.events import SubscriptionId
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandleReady,
    McpCallIdentity,
    WebDownloadIdentity,
)
from perdura.kernel.operation.handle_terminal_command import (
    handle_completion_command,
    settled_handle_ready,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.syscall.commands import RecordSyscallFailure
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)

_IDENTITY = McpCallIdentity(
    call_id="call-1",
    session_id="session-1",
    server_name="toolmaze",
    tool_name="get_flight_info",
)
_DEVELOPER_TEXT = "MCP call 'call-1' failed: MCPToolReturnedError: {'text': '...'}"
_SENTENCE = "get_flight_info returned an error: Cache Unavailable"


def _ready_of(error: SyscallError) -> HandleReady:
    command = handle_completion_command(
        HandleCompletionWithError(
            operation_id=OperationId("operation-1"),
            identity=_IDENTITY,
            operation="mcp.call",
            status=OperationOutcome.FAILED,
            error=error,
        ),
        context_id=ContextId("context-1"),
        owner_run_id=RunId("run-1"),
        command_id=CommandId("command-1"),
        occurred_at=OccurredAt(1.0),
    )
    assert isinstance(command.data, RecordSyscallFailure)
    return HandleReady.model_validate(command.data.visible_payload)


def _error(*, expected: bool) -> SyscallError:
    if expected:
        return expected_syscall_error(
            _SENTENCE,
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("mcp_call_failed"),
            summary=_DEVELOPER_TEXT,
            details={},
        )
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("mcp_call_failed"),
        developer=DeveloperDiagnostic(summary=_DEVELOPER_TEXT),
        agent_sentence=_DEVELOPER_TEXT,
        details={},
    )


def test_code_run_handle_terminal_preserves_failure_without_opening_inference() -> None:
    error = _error(expected=True)
    command = handle_completion_command(
        HandleCompletionWithError(
            operation_id=OperationId("download-operation"),
            identity=WebDownloadIdentity(
                download_id="download", url="https://download.test/file"
            ),
            operation="web.download",
            status=OperationOutcome.FAILED,
            error=error,
        ),
        context_id=ContextId("context-1"),
        owner_run_id=None,
        command_id=CommandId("command-1"),
        occurred_at=OccurredAt(1.0),
    )
    assert isinstance(command.data, RecordSyscallFailure)
    assert command.data.error == error
    assert command.data.visible_name is None


def test_the_ready_notice_states_the_sentence_a_failure_stated() -> None:
    ready = _ready_of(_error(expected=True))

    assert ready.error_summary == _SENTENCE
    assert (ready.context_id, ready.owner_run_id) == (
        ContextId("context-1"),
        RunId("run-1"),
    )


def test_the_ready_notice_of_an_unmigrated_failure_states_what_it_always_did() -> None:
    ready = _ready_of(_error(expected=False))

    assert ready.error_summary == _DEVELOPER_TEXT


def _operation(context_id: ContextId, run_id: RunId | None) -> OperationRecord:
    return OperationRecord(
        host_handle_source_operation_id=None,
        context_id=context_id,
        run_id=run_id,
        operation_id=OperationId("same-operation"),
        origin=StepOperationOrigin(step_id=StepId("step"))
        if run_id is not None
        else EventOperationOrigin(
            subscription_id=SubscriptionId("timer"), fired_message_id=MessageId("fired")
        ),
        request=SyscallRequest(
            name=SyscallName("mcp.call"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"identity": _IDENTITY.model_dump(mode="json")},
        ),
        request_message_id=MessageId("requested"),
        requested_at=OccurredAt(1),
        deadline_at=None,
        phase=OperationPhase.REQUEST_COMMITTED,
    )


@pytest.mark.parametrize("context_id", (ContextId("one"), ContextId("two")))
def test_reconciliation_notifies_the_exact_recorded_owner(context_id: ContextId):
    operation = _operation(context_id, RunId("same-run"))
    ready = settled_handle_ready(
        operation, status=OperationOutcome.FAILED, error_summary=_SENTENCE
    )
    assert ready is not None
    assert (ready.context_id, ready.owner_run_id) == (context_id, RunId("same-run"))
    assert ready.operation_id == operation.operation_id
    assert ready.identity == _IDENTITY
    assert ready.error_summary == _SENTENCE


def test_an_autonomous_operation_does_not_invent_a_waiting_run():
    operation = _operation(ContextId("event-owner"), None)
    assert (
        settled_handle_ready(
            operation, status=OperationOutcome.SUCCEEDED, error_summary=None
        )
        is None
    )
