from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.upgraded_history import upgraded_state
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    CollectInputRequest,
    InputField,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.plugin.provider import (
    ProviderAttempt,
    ProviderErrorCode,
    UsageMetrics,
)
from perdura.abi.tool.availability import AgentRole
from perdura.cli.composition import trajectory
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.kernel.communication.context_opening import (
    opening_communication_facts,
    operator_channel_id,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    ChannelCreated,
    EndpointRegistered,
    MemberAdded,
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.run_manifest import RunContextBounds, project_run_manifest
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

CONTEXT = ContextId("context-1")


def _released_state(run_id: str) -> ContextState:
    """A Context one Run of a released build ended in, as that build stored it."""

    communication = CommunicationState()
    descriptor = responsible_descriptor(CONTEXT)
    for message in opening_communication_facts(
        responsible=descriptor,
        parent_endpoint=None,
        opening_message_id=MessageId("opened"),
        occurred_at=OccurredAt(1),
        communication=communication,
    ):
        communication = reduce_communication(communication, message)
    record = ContextRecord(
        context_id=CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Trajectory",
        instructions="Test",
        opened_message_id=MessageId("opened"),
        responsible_endpoint_id=context_endpoint_id(CONTEXT),
        declarations=ContextDeclarations(
            settings=ExecutionSettings(default_model_id="test-model")
        ),
    )
    initial = ContextState(
        record=record,
        communication=communication,
    )
    state = admit_run(
        initial,
        RunInvocation(
            context_id=CONTEXT,
            run_id=RunId(run_id),
            operation_id=OperationId(f"invoke-{run_id}"),
        ),
        ContextLineage(nodes=(record,)),
        configuration=resolve_context(ContextLineage(nodes=(record,))),
        responsible=descriptor,
        system_recovery_ceiling=3,
    )
    run = run_by_id(state, RunId(run_id)).model_copy(
        update={
            "phase": RunPhase.SUCCEEDED,
            "attempt": 1,
            "admitted_at": OccurredAt(1),
            "started_at": OccurredAt(2),
            "settled_at": OccurredAt(3),
        }
    )
    return state.model_copy(update={"runs": (run,)})


def _state(run_id: str) -> ContextState:
    return upgraded_state(_released_state(run_id))


def test_trajectory_export_writes_canonical_members_and_manifest(
    tmp_path: Path,
) -> None:
    output = tmp_path / "result" / "perdura-trajectory.zip"
    files, manifest = trajectory.build_trajectory_files(
        state=_state("run-1"),
        context_id="context-1",
    )
    trajectory.write_zip_exclusive(output, files)
    with ZipFile(output) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("manifest.json"))
    assert {
        "manifest.json",
        "canonical/operations.jsonl",
        "canonical/inferences.jsonl",
        "canonical/inference_prompts.jsonl",
        "canonical/context_full.jsonl",
        "canonical/code_runs.jsonl",
        "canonical/work_items.jsonl",
        "canonical/file_events.jsonl",
        "canonical/context_budget_crossings.jsonl",
        "canonical/context.json",
        "canonical/usage.json",
        "canonical/chat.jsonl",
        "canonical/python_value_bodies.jsonl",
    } == names
    assert manifest["context_id"] == "context-1"
    # The fixture's one Inference settled, so its trajectory is complete.
    assert manifest["complete"] is True
    assert manifest["schema_version"] == 3
    assert {row["path"] for row in manifest["files"]} == names - {"manifest.json"}
    assert files["canonical/python_value_bodies.jsonl"] == b""
    assert "Channel communication projection" in manifest["data_sources"]
    with ZipFile(output) as archive:
        chat_entries = [
            json.loads(line)
            for line in archive.read("canonical/chat.jsonl")
            .decode("utf-8")
            .splitlines()
        ]
    assert len(chat_entries) == 1
    assert chat_entries[0]["source"] == "context"
    assert chat_entries[0]["instructions"] == "Test"

    output.write_bytes(b"sentinel")
    with pytest.raises(FileExistsError):
        trajectory.write_zip_exclusive(output, files)
    assert output.read_bytes() == b"sentinel"


_CHAT_RUN_ID = "run-chat"
_CHAT_CHANNEL_ID = operator_channel_id(CONTEXT)
_CHAT_APPROVAL_REQUEST_ID = MessageId("chat-approval-request")
_CHAT_APPROVAL_RESPONSE_ID = MessageId("chat-approval-response")
_CHAT_FORM_REQUEST_ID = MessageId("chat-form-request")

_CHAT_APPROVAL = ApprovalRequest(
    intent=InteractionIntent.APPROVAL,
    title="Approve deploy",
    goal_epoch=0,
    permissions=(
        PermissionRequest(
            requirements=(
                PermissionRequirement(
                    object=ExecutionEnvironmentPermissionObject(
                        instance_id=LOCAL_INSTANCE_ID,
                        context_id=CONTEXT,
                        boundary=ExecutionEnvironmentBoundary.SANDBOX,
                        principal_identity="trajectory-sandbox-principal",
                    ),
                    level=PermissionLevel.READ_WRITE,
                ),
            ),
            reason="release window is open",
        ),
    ),
)
_CHAT_FORM = CollectInputRequest(
    intent=InteractionIntent.COLLECT_INPUT,
    title="Release notes",
    body="Describe the release",
    fields=(InputField(key="summary", label="Summary"),),
)


def _chat_fact(
    message_id: str,
    name: MessageName,
    payload: object,
    *,
    at: float,
    source: object,
    reply_to: str | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=source,
            at=OccurredAt(at),
            reply_to=MessageId(reply_to) if reply_to is not None else None,
        ),
        data=payload,
    )


def _state_with_channel_history(run_id: str) -> ContextState:
    """A Context whose operator Channel has chat and answered/unanswered requests.

    Oldest to newest: a plain user text message, an assistant text reply, an
    earlier interaction request that is already answered, that request's
    response, and a later interaction request (a form) still awaiting a reply.
    """

    task_endpoint = context_endpoint_id(CONTEXT)
    dashboard_endpoint = dashboard_endpoint_id(CONTEXT)
    typed_run_id = RunId(run_id)
    runtime_source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test-trajectory-chat"),
    )
    facts = [
        _chat_fact(
            "endpoint-task",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=task_endpoint,
                    descriptor=responsible_descriptor(CONTEXT),
                )
            ),
            at=1.0,
            source=runtime_source,
        ),
        _chat_fact(
            "endpoint-dashboard",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=dashboard_endpoint,
                    descriptor=ImEndpointDescriptor(
                        kind=EndpointKind.IM,
                        platform="dashboard",
                        profile_id=None,
                        profile_owner=None,
                        connection="default",
                        session=str(CONTEXT),
                        name="Dashboard",
                        owner_context_id=CONTEXT,
                    ),
                )
            ),
            at=2.0,
            source=runtime_source,
        ),
        _chat_fact(
            "channel",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(channel_id=_CHAT_CHANNEL_ID, name="Primary")
            ),
            at=3.0,
            source=runtime_source,
        ),
        _chat_fact(
            "member-task",
            MEMBER_ADDED,
            MemberAdded(channel_id=_CHAT_CHANNEL_ID, endpoint_id=task_endpoint),
            at=4.0,
            source=runtime_source,
        ),
        _chat_fact(
            "member-dashboard",
            MEMBER_ADDED,
            MemberAdded(channel_id=_CHAT_CHANNEL_ID, endpoint_id=dashboard_endpoint),
            at=5.0,
            source=runtime_source,
        ),
        _chat_fact(
            "msg-user-text",
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_CHAT_CHANNEL_ID,
                sender_endpoint_id=dashboard_endpoint,
                origin=None,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="Please summarize this."
                ),
                attachments=(),
            ),
            at=6.0,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=dashboard_endpoint
            ),
        ),
        _chat_fact(
            "msg-assistant-reply",
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_CHAT_CHANNEL_ID,
                sender_endpoint_id=task_endpoint,
                origin=CommunicationOrigin(
                    context_id=CONTEXT, run_id=typed_run_id, step_id=StepId("step-1")
                ),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="Here is the summary."
                ),
                attachments=(),
            ),
            at=7.0,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=task_endpoint
            ),
        ),
        _chat_fact(
            str(_CHAT_APPROVAL_REQUEST_ID),
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_CHAT_CHANNEL_ID,
                sender_endpoint_id=task_endpoint,
                origin=None,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=CONTEXT,
                    run_id=typed_run_id,
                    request=_CHAT_APPROVAL,
                ),
                attachments=(),
            ),
            at=8.0,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=task_endpoint
            ),
        ),
        _chat_fact(
            str(_CHAT_APPROVAL_RESPONSE_ID),
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_CHAT_CHANNEL_ID,
                sender_endpoint_id=dashboard_endpoint,
                origin=None,
                content=InteractionResponseContent(
                    kind=MessageContentKind.INTERACTION_RESPONSE,
                    response=ApprovalResponse(
                        intent=InteractionIntent.APPROVAL,
                        decision=ApprovalDecision.APPROVE,
                    ),
                ),
                attachments=(),
            ),
            at=9.0,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=dashboard_endpoint
            ),
            reply_to=str(_CHAT_APPROVAL_REQUEST_ID),
        ),
        _chat_fact(
            str(_CHAT_FORM_REQUEST_ID),
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_CHAT_CHANNEL_ID,
                sender_endpoint_id=task_endpoint,
                origin=None,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=CONTEXT,
                    run_id=typed_run_id,
                    request=_CHAT_FORM,
                ),
                attachments=(),
            ),
            at=10.0,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=task_endpoint
            ),
        ),
    ]
    communication = CommunicationState()
    for fact in facts:
        communication = reduce_communication(communication, fact)

    state = _released_state(run_id)
    run = run_by_id(state, typed_run_id).model_copy(
        update={"phase": RunPhase.RUNNING, "settled_at": None}
    )
    return upgraded_state(
        state.model_copy(update={"communication": communication, "runs": (run,)})
    )


def test_trajectory_export_chat_jsonl_covers_chat_and_interaction_in_order() -> None:
    files, _manifest = trajectory.build_trajectory_files(
        state=_state_with_channel_history(_CHAT_RUN_ID),
        context_id="context-1",
    )
    lines = files["canonical/chat.jsonl"].decode("utf-8").splitlines()
    all_entries = [json.loads(line) for line in lines]

    assert len(all_entries) == 6
    assert all_entries[0]["source"] == "context"
    entries = all_entries[1:]
    assert len(entries) == 5
    assert all(entry["source"] == "channel" for entry in entries)
    assert [entry["message_id"] for entry in entries] == [
        "msg-user-text",
        "msg-assistant-reply",
        str(_CHAT_APPROVAL_REQUEST_ID),
        str(_CHAT_APPROVAL_RESPONSE_ID),
        str(_CHAT_FORM_REQUEST_ID),
    ]
    # Oldest to newest.
    assert [entry["created_at"] for entry in entries] == sorted(
        entry["created_at"] for entry in entries
    )

    user_text, assistant_reply, answered_request, response, awaiting_request = entries
    assert user_text["data"]["kind"] == "text"
    assert user_text["data"]["text"] == "Please summarize this."
    assert user_text["meta"]["sender_is_user"] is True
    assert assistant_reply["data"]["kind"] == "text"
    assert assistant_reply["data"]["text"] == "Here is the summary."
    assert assistant_reply["meta"]["sender_is_user"] is False

    assert answered_request["data"]["kind"] == "interaction_request"
    assert answered_request["data"]["lifecycle"]["state"] == "answered"
    assert response["data"]["kind"] == "interaction_response"
    assert response["meta"]["reply_parent"]["message_id"] == str(
        _CHAT_APPROVAL_REQUEST_ID
    )

    assert awaiting_request["data"]["kind"] == "interaction_request"
    assert awaiting_request["data"]["lifecycle"]["state"] == "awaiting_response"


def _succeeded_operation(
    *,
    operation_id: OperationId,
    run_id: str,
    name: str,
    arguments: object,
    result_value: object,
    requested_at: float,
    terminal_at: float,
    step_id: str,
) -> NativeOperationRecord:
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=operation_id,
        context_id=CONTEXT,
        run_id=RunId(run_id),
        origin=StepOperationOrigin(step_id=StepId(step_id)),
        request=SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments=arguments,
        ),
        request_message_id=MessageId(f"{operation_id}-request"),
        deadline_at=None,
        requested_at=OccurredAt(requested_at),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"{operation_id}-terminal"),
        terminal_at=OccurredAt(terminal_at),
        result=SyscallResult(value=result_value),
        error=None,
    )


def _released_operations(
    run_id: str,
    operations: tuple[NativeOperationRecord, ...],
    *,
    steps: tuple[StepProjection, ...] = (),
) -> ContextState:
    state = _released_state(run_id)
    run = run_by_id(state, RunId(run_id))
    run = run.model_copy(update={"step_ids": tuple(step.step_id for step in steps)})
    return state.model_copy(
        update={
            "runs": (run,),
            "steps": steps,
            "operations": NativeOperationState(operations=operations),
        }
    )


def _settled_step(*, step_id: str, run_id: str, index: int) -> StepProjection:
    return _step(step_id=step_id, run_id=run_id, index=index).model_copy(
        update={
            "terminal_message_id": MessageId(f"{step_id}-terminal"),
            "terminal_at": OccurredAt(2.0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=PythonValueRef(python_value_id="a" * 64)),
                error=None,
            ),
        }
    )


def _step(*, step_id: str, run_id: str, index: int) -> StepProjection:
    return StepProjection(
        context_id=CONTEXT,
        step_id=StepId(step_id),
        run_id=RunId(run_id),
        seq=index,
        attempt=1,
        started_message_id=MessageId(f"{step_id}-started"),
        started_at=OccurredAt(1.0),
        inbox_message_ids=(),
        execution=None,
        terminal_message_id=None,
        terminal_at=None,
        terminal=None,
    )


def test_a_trajectory_shows_where_its_context_could_not_be_compacted() -> None:
    run_id = "run-compacted"
    steps = tuple(
        _step(step_id=f"step-{index}", run_id=run_id, index=index) for index in range(2)
    )
    state = _released_operations(run_id, (), steps=steps)
    crossing = ContextBudgetCrossing(
        step_index=StepSeq(1), projected_tokens=9000, context_window=8000
    )
    state = state.model_copy(
        update={
            "conversation": state.conversation.model_copy(
                update={"context_budget_crossings": (crossing,)}
            )
        }
    )

    files, _manifest = trajectory.build_trajectory_files(
        state=upgraded_state(state), context_id="context-1"
    )

    assert _jsonl_rows(files, "canonical/context_budget_crossings.jsonl") == [
        {"step_index": 1, "projected_tokens": 9000, "context_window": 8000}
    ]


def test_trajectory_export_chat_jsonl_merges_assistant_and_tool_call_when_channel_is_empty() -> (
    None
):
    run_id = "run-merge"
    tool_operation = _succeeded_operation(
        operation_id=OperationId("op-tool-call"),
        run_id=run_id,
        name="shell.run",
        arguments={"command": "echo hi"},
        result_value={"stdout": "hi\n", "exit_code": 0},
        requested_at=10.0,
        terminal_at=10.5,
        step_id="step-1",
    )
    infer_operation = _succeeded_operation(
        operation_id=OperationId("op-model-infer"),
        run_id=run_id,
        name="model.infer",
        arguments={"driver": {}, "parser_version": 1},
        result_value={
            "content": "Running the command now.",
            "reasoning_content": None,
            "finish_reason": "stop",
            "usage": {},
        },
        requested_at=11.0,
        terminal_at=11.5,
        step_id="step-1",
    )
    state = upgraded_state(
        _released_operations(
            run_id,
            (tool_operation, infer_operation),
            steps=(_settled_step(step_id="step-1", run_id=run_id, index=0),),
        )
    )
    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id="context-1",
    )
    chat_entries = [
        json.loads(line)
        for line in files["canonical/chat.jsonl"].decode("utf-8").splitlines()
    ]
    inference_entries = _jsonl_rows(files, "canonical/inferences.jsonl")
    operation_entries = [
        json.loads(line)
        for line in files["canonical/operations.jsonl"].decode("utf-8").splitlines()
    ]

    assert len(chat_entries) == 3
    assert [entry["source"] for entry in chat_entries] == [
        "context",
        "tool_call",
        "assistant",
    ]
    description_entry, tool_call_entry, assistant_entry = chat_entries
    assert not any(
        entry["source"] == "tool_call" and entry["request"]["name"] == "model.infer"
        for entry in chat_entries
    )

    assert len(inference_entries) == 1
    assert assistant_entry["assistant_text"] == inference_entries[0]["assistant_text"]
    assert assistant_entry["finish_reason"] == inference_entries[0]["finish_reason"]
    assert assistant_entry["requested_at"] == inference_entries[0]["requested_at"]

    tool_operation_entry = next(
        entry
        for entry in operation_entries
        if entry["operation_id"] == str(tool_operation.operation_id)
    )
    assert tool_call_entry["request"] == tool_operation_entry["request"]
    assert tool_call_entry["result"] == tool_operation_entry["result"]


def test_trajectory_export_names_the_execution_that_changed_the_workspace() -> None:
    run_id = "run-workspace-changed"
    step_count = 5
    steps = tuple(
        _step(step_id=f"step-{index}", run_id=run_id, index=index)
        for index in range(step_count)
    )
    write_operation = _succeeded_operation(
        operation_id=OperationId("op-file-write"),
        run_id=run_id,
        name="file.write",
        arguments={"path": "workspace/changed.txt"},
        result_value={"ok": True},
        requested_at=5.0,
        terminal_at=5.5,
        step_id="step-2",
    )
    state = upgraded_state(
        _released_operations(run_id, (write_operation,), steps=steps)
    )

    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id="context-1",
    )

    assert {
        row["code_run_id"]: row["workspace_changed"]
        for row in _jsonl_rows(files, "canonical/code_runs.jsonl")
    } == {
        "step-0": False,
        "step-1": False,
        "step-2": True,
        "step-3": False,
        "step-4": False,
    }

    file_events = [
        json.loads(line)
        for line in files["canonical/file_events.jsonl"].decode("utf-8").splitlines()
    ]
    assert len(file_events) == 1
    assert file_events[0]["code_run_id"] == "step-2"
    assert file_events[0]["path"] == "workspace/changed.txt"


def _jsonl_rows(files: dict[str, bytes], path: str) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in files[path].decode("utf-8").splitlines()
        if line.strip()
    ]


def _text_count(content: bytes, text: str) -> int:
    """How often one recorded text occurs in a JSON member."""

    return content.count(json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8"))


def test_trajectory_export_counts_every_provider_call_of_released_work() -> None:
    run_id = "run-billed"
    billed = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    succeeded = _succeeded_operation(
        operation_id=OperationId("op-succeeded"),
        run_id=run_id,
        name="model.infer",
        arguments={},
        result_value={
            "content": "hello",
            "finish_reason": "stop",
            "usage": billed,
        },
        requested_at=10.0,
        terminal_at=10.5,
        step_id="step-1",
    )
    failed = succeeded.model_copy(
        update={
            "operation_id": OperationId("op-failed"),
            "origin": StepOperationOrigin(step_id=StepId("step-2")),
            "requested_at": OccurredAt(20.0),
            "terminal_at": OccurredAt(20.5),
            "outcome": OperationOutcome.FAILED,
            "result": None,
            "error": SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("empty_completion"),
                developer=DeveloperDiagnostic(
                    summary="Model inference failed after provider reliability processing"
                ),
                agent_sentence="Model inference failed after provider reliability processing",
                details={},
                usage=UsageMetrics.model_validate(billed),
                prior_attempts=(
                    ProviderAttempt(
                        code=ProviderErrorCode.EMPTY_COMPLETION,
                        usage=UsageMetrics.model_validate(billed),
                    ),
                ),
                provider_called=True,
            ),
        }
    )
    state = upgraded_state(
        _released_operations(
            run_id,
            (succeeded, failed),
            steps=tuple(
                _settled_step(step_id=f"step-{index}", run_id=run_id, index=index - 1)
                for index in (1, 2)
            ),
        )
    )

    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id="context-1",
    )

    usage = json.loads(files["canonical/usage.json"])
    assert usage["input_tokens"] == 30
    assert usage["output_tokens"] == 15
    assert usage["request_count"] == 3


def test_trajectory_export_context_usage_covers_every_context_inference() -> None:
    """Every Inference of one Context contributes to the usage and CodeRuns."""

    parent_id = "run-parent"
    child_id = "run-child"
    parent_op = _succeeded_operation(
        operation_id=OperationId("op-parent"),
        run_id=parent_id,
        name="model.infer",
        arguments={},
        result_value={
            "content": "parent",
            "finish_reason": "stop",
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        },
        requested_at=10.0,
        terminal_at=10.5,
        step_id="step-parent",
    )
    child_op = _succeeded_operation(
        operation_id=OperationId("op-child"),
        run_id=child_id,
        name="model.infer",
        arguments={},
        result_value={
            "content": "child",
            "finish_reason": "stop",
            "usage": {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24},
        },
        requested_at=11.0,
        terminal_at=11.5,
        step_id="step-child",
    )
    parent = _released_operations(
        parent_id,
        (parent_op,),
        steps=(_settled_step(step_id="step-parent", run_id=parent_id, index=0),),
    )
    child = _released_operations(
        child_id,
        (child_op,),
        steps=(_settled_step(step_id="step-child", run_id=child_id, index=1),),
    )
    state = upgraded_state(
        parent.model_copy(
            update={
                "runs": parent.runs + child.runs,
                "steps": parent.steps + child.steps,
                "operations": NativeOperationState(operations=(parent_op, child_op)),
            }
        )
    )

    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id="context-1",
    )

    usage = json.loads(files["canonical/usage.json"])
    assert usage["input_tokens"] == 30
    assert usage["request_count"] == 2
    assert [
        row["code_run_id"] for row in _jsonl_rows(files, "canonical/code_runs.jsonl")
    ] == ["step-parent", "step-child"]


def _recorded_manifest(
    name: str, *, at: float, bounds: RunContextBounds
) -> trajectory.RecordedRunManifest:
    return trajectory.RecordedRunManifest(
        message_id=MessageId(name),
        recorded_at=OccurredAt(at),
        manifest=project_run_manifest(bounds),
    )


_BOUNDS = RunContextBounds(
    observation_window=3, observation_window_ceiling=9, context_window=128_000
)
_WIDER = RunContextBounds(
    observation_window=5, observation_window_ceiling=12, context_window=128_000
)


def test_the_manifest_names_every_set_of_bounds_the_context_ran_under() -> None:
    state = upgraded_state(
        long_context(runs=1, steps_per_run=3, messages_per_run=0).state
    )
    starts = sorted(float(record.submitted_at) for record in state.code_runs.records)
    assert len(starts) == 3
    superseded = _recorded_manifest("superseded", at=0.0, bounds=_BOUNDS)
    first = _recorded_manifest("first", at=starts[0] - 1.0, bounds=_BOUNDS)
    restarted = _recorded_manifest("restarted", at=starts[1] - 1.0, bounds=_WIDER)
    later = _recorded_manifest("later", at=starts[-1] + 1.0, bounds=_BOUNDS)

    _files, manifest = trajectory.build_trajectory_files(
        state=state,
        context_id=str(LONG_CONTEXT_ID),
        run_manifests=(later, restarted, superseded, first),
    )

    assert manifest["run_manifests"] == [
        {
            "recorded_at": starts[0] - 1.0,
            **project_run_manifest(_BOUNDS).model_dump(mode="json"),
        },
        {
            "recorded_at": starts[1] - 1.0,
            **project_run_manifest(_WIDER).model_dump(mode="json"),
        },
    ]
    assert [entry["observation_window"] for entry in manifest["run_manifests"]] == [
        3,
        5,
    ]


def test_a_context_with_no_recorded_manifest_names_no_configuration() -> None:
    _files, manifest = trajectory.build_trajectory_files(
        state=_state("run-1"), context_id="context-1"
    )

    assert manifest["run_manifests"] == []


def test_a_cache_failure_is_not_reported_as_an_existing_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance = tmp_path / "instance"
    store = context_store_path(instance, CONTEXT)
    store.parent.mkdir(parents=True)
    store.write_bytes(b"")
    cache_root = instance_cache_root(instance)
    cache_root.parent.mkdir(parents=True, exist_ok=True)
    cache_root.write_bytes(b"not a directory")
    output = tmp_path / "trajectory.zip"

    result = trajectory.run_trajectory_export(
        paths=build_instance_paths(repo_root=tmp_path, instance_dir=instance),
        context_id=str(CONTEXT),
        output=output,
    )

    assert result == 1
    assert not output.exists()
    error = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert error["error_code"] == "trajectory_export_failed"
