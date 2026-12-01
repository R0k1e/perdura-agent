from __future__ import annotations

import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.recorded_prompt_histories import (
    SECOND_STATIC_PROMPT,
    as_compression_step,
    summarized_through,
    with_second_front,
)
from helpers.trajectory_prompt_members import (
    PROMPT_DEFINITIONS_MEMBER,
    STEP_PROMPTS_MEMBER,
    prompt_definitions,
    reconstructed_snapshots,
    step_prompt_lines,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    OperationState,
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
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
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
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.models import (
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.instance.run_manifest import RunContextBounds, project_run_manifest
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.recorded_prompt import (
    assemble_recorded_prompt,
    recorded_run_history,
)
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


def _state(run_id: str) -> ContextState:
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
        goal="Test",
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
    run = state.run(RunId(run_id)).model_copy(
        update={
            "phase": RunPhase.SUCCEEDED,
            "attempt": 1,
            "admitted_at": OccurredAt(1),
            "started_at": OccurredAt(2),
            "settled_at": OccurredAt(3),
        }
    )
    return state.model_copy(update={"runs": (run,)})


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
        "canonical/steps.jsonl",
        "canonical/completions.jsonl",
        "canonical/file_events.jsonl",
        "canonical/prompts.jsonl",
        "canonical/context_budget_crossings.jsonl",
        "canonical/context.json",
        "canonical/result.json",
        "canonical/usage.json",
        "canonical/chat.jsonl",
        "canonical/python_value_bodies.jsonl",
        STEP_PROMPTS_MEMBER,
        PROMPT_DEFINITIONS_MEMBER,
    } == names
    assert manifest["context_id"] == "context-1"
    # The fixture's goal is still pending, so its trajectory is not complete.
    assert manifest["complete"] is False
    assert {row["path"] for row in manifest["files"]} == names - {"manifest.json"}
    # A Task none of whose Steps recorded a prompt has both members, empty.
    assert {
        row["path"]: (row["byte_size"], row["record_count"])
        for row in manifest["files"]
        if row["path"] in {STEP_PROMPTS_MEMBER, PROMPT_DEFINITIONS_MEMBER}
    } == {STEP_PROMPTS_MEMBER: (0, 0), PROMPT_DEFINITIONS_MEMBER: (0, 0)}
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
    assert chat_entries[0]["source"] == "context_goal"
    assert chat_entries[0]["arguments_excerpt"] is None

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

    state = _state(run_id)
    run = state.run(typed_run_id).model_copy(
        update={"phase": RunPhase.RUNNING, "settled_at": None}
    )
    return state.model_copy(update={"communication": communication, "runs": (run,)})


def test_trajectory_export_chat_jsonl_covers_chat_and_interaction_in_order() -> None:
    files, _manifest = trajectory.build_trajectory_files(
        state=_state_with_channel_history(_CHAT_RUN_ID),
        context_id="context-1",
    )
    lines = files["canonical/chat.jsonl"].decode("utf-8").splitlines()
    all_entries = [json.loads(line) for line in lines]

    assert len(all_entries) == 6
    assert all_entries[0]["source"] == "context_goal"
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
) -> OperationRecord:
    return OperationRecord(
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


def _state_with_operations_and_no_channel(
    run_id: str,
    operations: tuple[OperationRecord, ...],
    *,
    steps: tuple[StepProjection, ...] = (),
) -> ContextState:
    state = _state(run_id)
    run = state.run(RunId(run_id))
    run = run.model_copy(update={"step_ids": tuple(step.step_id for step in steps)})
    return state.model_copy(
        update={
            "runs": (run,),
            "steps": steps,
            "operations": OperationState(operations=operations),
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


def test_a_trajectory_shows_where_its_context_was_compacted_and_where_it_could_not_be() -> (
    None
):
    run_id = "run-compacted"
    compression = _step(step_id="step-1", run_id=run_id, index=1).model_copy(
        update={
            "mode": StepMode.COMPRESSION,
            "code_history_compaction": CodeHistoryCompactionPlan(
                source_step_range=CodeHistorySourceRange(
                    start_step_index=StepSeq(0), end_step_index=StepSeq(0)
                ),
                keep_steps=0,
                mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
                source_characters=4000,
            ),
        }
    )
    steps = (_step(step_id="step-0", run_id=run_id, index=0), compression)
    state = _state_with_operations_and_no_channel(run_id, (), steps=steps)
    crossing = ContextBudgetCrossing(
        step_index=StepSeq(2), projected_tokens=9000, context_window=8000
    )
    state = state.model_copy(
        update={
            "conversation": state.conversation.model_copy(
                update={"context_budget_crossings": (crossing,)}
            )
        }
    )

    files, _manifest = trajectory.build_trajectory_files(
        state=state, context_id="context-1"
    )

    rows = _jsonl_rows(files, "canonical/steps.jsonl")
    assert [(row["mode"], row["compaction"]) for row in rows] == [
        ("normal", None),
        (
            "compression",
            {
                "prefix_mode": "retained_turns_summary",
                "start_step_index": 0,
                "end_step_index": 0,
                "source_characters": 4000,
            },
        ),
    ]
    assert _jsonl_rows(files, "canonical/context_budget_crossings.jsonl") == [
        {"step_index": 2, "projected_tokens": 9000, "context_window": 8000}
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
    state = _state_with_operations_and_no_channel(
        run_id, (tool_operation, infer_operation)
    )
    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id="context-1",
    )
    chat_entries = [
        json.loads(line)
        for line in files["canonical/chat.jsonl"].decode("utf-8").splitlines()
    ]
    completion_entries = [
        json.loads(line)
        for line in files["canonical/completions.jsonl"].decode("utf-8").splitlines()
    ]
    operation_entries = [
        json.loads(line)
        for line in files["canonical/operations.jsonl"].decode("utf-8").splitlines()
    ]

    assert len(chat_entries) == 3
    assert [entry["source"] for entry in chat_entries] == [
        "context_goal",
        "tool_call",
        "assistant",
    ]
    description_entry, tool_call_entry, assistant_entry = chat_entries
    assert not any(
        entry["source"] == "tool_call" and entry["request"]["name"] == "model.infer"
        for entry in chat_entries
    )

    assert len(completion_entries) == 1
    assert assistant_entry["assistant_text"] == completion_entries[0]["assistant_text"]
    assert assistant_entry["reasoning"] == completion_entries[0]["reasoning"]
    assert assistant_entry["finish_reason"] == completion_entries[0]["finish_reason"]
    assert assistant_entry["requested_at"] == completion_entries[0]["requested_at"]

    tool_operation_entry = next(
        entry
        for entry in operation_entries
        if entry["operation_id"] == str(tool_operation.operation_id)
    )
    assert tool_call_entry["request"] == tool_operation_entry["request"]
    assert tool_call_entry["result"] == tool_operation_entry["result"]


def test_trajectory_export_completions_jsonl_gains_requested_at() -> None:
    run_id = "run-merge-completions"
    infer_operation = _succeeded_operation(
        operation_id=OperationId("op-model-infer-2"),
        run_id=run_id,
        name="model.infer",
        arguments={},
        result_value={
            "content": "hello",
            "reasoning_content": "Considering the result.",
            "finish_reason": "stop",
            "usage": {},
        },
        requested_at=42.0,
        terminal_at=42.5,
        step_id="step-1",
    )
    state = _state_with_operations_and_no_channel(run_id, (infer_operation,))
    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id="context-1",
    )
    completion_entries = [
        json.loads(line)
        for line in files["canonical/completions.jsonl"].decode("utf-8").splitlines()
    ]
    assert len(completion_entries) == 1
    assert completion_entries[0]["requested_at"] == 42.0
    assert completion_entries[0]["reasoning"] == "Considering the result."
    assert (
        completion_entries[0]["response"]["reasoning_content"]
        == "Considering the result."
    )


def test_trajectory_export_workspace_changed_scans_file_events_once_per_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TRAJECTORY-EXPORT-STEP-RECORDS-ARE-LINEAR: `build_trajectory_files` used to
    call `_recorded_files` (itself a full scan of every Step of this Task and
    every Operation of the Job) once per Step inside the `step_records` loop,
    so `step_recorded_file_operations` calls grew with
    steps_in_task^2 rather than steps_in_task. This reproduces that shape with
    5 Steps -- only one of which recorded a file write -- and pins both the
    call count (linear, not quadratic) and the per-Step `workspace_changed`
    correctness the old quadratic form was also computing."""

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
    state = _state_with_operations_and_no_channel(
        run_id, (write_operation,), steps=steps
    )

    scanned_step_ids: list[str] = []
    real_step_recorded_file_operations = trajectory.step_recorded_file_operations

    def _counting_step_recorded_file_operations(
        state: object, step_id: object
    ) -> object:
        scanned_step_ids.append(str(step_id))
        return real_step_recorded_file_operations(state, step_id)

    monkeypatch.setattr(
        trajectory,
        "step_recorded_file_operations",
        _counting_step_recorded_file_operations,
    )

    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id="context-1",
    )

    assert scanned_step_ids == [f"step-{index}" for index in range(step_count)]

    step_entries = {
        entry["step_id"]: entry
        for entry in (
            json.loads(line)
            for line in files["canonical/steps.jsonl"].decode("utf-8").splitlines()
        )
    }
    assert {
        step_id: entry["workspace_changed"] for step_id, entry in step_entries.items()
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
    assert file_events[0]["step_id"] == "step-2"
    assert file_events[0]["path"] == "workspace/changed.txt"


_STEP_RECORD_KEYS = {
    "step_index",
    "step_id",
    "context_id",
    "attempt",
    "generated_code",
    "summary",
    "execution_start",
    "execution_end",
    "duration_ms",
    "terminal",
    "text_output",
    "operation_ids",
    "retried",
    "workspace_changed",
    "mode",
    "compaction",
}
_PROMPT_INDEX_KEYS = {"operation_id", "step_id"}
_LARGE_STATIC_PROMPT = "PROMPT-A-" + ("W" * 8000)
_KNOWN_MISSING = [
    "provider HTTP envelopes and stream chunks were not persisted by Perdura",
    "provider/model identity is null when absent from persisted OperationRecord data",
    "retry attempt envelopes are not present in the current persisted OperationRecord schema",
    "MIME is unavailable for persisted file operations",
]
_LONG_RUN = RunId("run-0")


def _jsonl_rows(files: dict[str, bytes], path: str) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in files[path].decode("utf-8").splitlines()
        if line.strip()
    ]


def _exported(
    state: ContextState,
) -> dict[str, bytes]:
    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id=str(LONG_CONTEXT_ID),
    )
    return files


def _assembled_snapshots(
    state: ContextState, run_id: RunId
) -> dict[str, dict[str, object]]:
    """What `assemble_recorded_prompt` returns for each Step Job state assembles."""

    return {
        str(step.step_id): prompt.model_dump(mode="json")
        for step in state.steps_of(run_id)
        for prompt in (assemble_recorded_prompt(step.step_id, state),)
        if prompt is not None
    }


def _text_count(content: bytes, text: str) -> int:
    """How often one recorded text occurs in a JSON member."""

    return content.count(json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8"))


def test_trajectory_export_stores_each_step_as_one_line() -> None:
    """TET-A-STEP-IS-ONE-LINE, TET-A-FRONT-IS-STORED-ONCE and the round trip."""

    job = long_context(
        runs=1,
        steps_per_run=12,
        messages_per_run=4,
    )
    own_steps = job.state.steps_of(_LONG_RUN)
    written_step = own_steps[1]
    write_operation = _succeeded_operation(
        operation_id=OperationId("op-file-write"),
        run_id=str(_LONG_RUN),
        name="file.write",
        arguments={"path": "workspace/changed.txt"},
        result_value={"ok": True},
        requested_at=float(written_step.started_at) + 6.0,
        terminal_at=float(written_step.started_at) + 6.5,
        step_id=str(written_step.step_id),
    )
    state = job.state.model_copy(
        update={
            "operations": OperationState(
                operations=(*job.state.operations.operations, write_operation)
            )
        }
    )
    files, manifest = trajectory.build_trajectory_files(
        state=state,
        context_id=str(LONG_CONTEXT_ID),
    )

    recorded_steps = [
        step for step in own_steps if state.step_prompts.get(step.step_id) is not None
    ]
    # The fixture's ninth Step asked for no decision and recorded no prompt.
    assert len(recorded_steps) == len(own_steps) - 1
    lines = step_prompt_lines(files)
    assert [line["step_id"] for line in lines] == [
        str(step.step_id) for step in recorded_steps
    ]
    assert [line["step_index"] for line in lines] == [
        int(step.seq) for step in recorded_steps
    ]
    assert [line["operation_id"] for line in lines] == [
        str(decision.operation_id)
        for step in recorded_steps
        for decision in (state.operations.decision_of(step.step_id),)
        if decision is not None
    ]
    assert {
        str(step.step_id): _text_count(
            files[STEP_PROMPTS_MEMBER],
            record.turn.mailbox_content,
        )
        for step in recorded_steps
        for record in (state.step_prompts.get(step.step_id),)
        if record is not None
    } == {str(step.step_id): 1 for step in recorded_steps}

    fronts = prompt_definitions(files)
    assert {line["definition_digest"] for line in lines} == set(fronts)
    assert len(fronts) == 1
    (front,) = fronts.values()
    static_prompt = front["static_prompt_content"]
    assert isinstance(static_prompt, str)
    assert {
        path: _text_count(content, static_prompt)
        for path, content in files.items()
        if path not in {"canonical/message_log.jsonl", "manifest.json"}
    } == {
        path: 1 if path == PROMPT_DEFINITIONS_MEMBER else 0
        for path in files
        if path not in {"canonical/message_log.jsonl", "manifest.json"}
    }

    assembled = _assembled_snapshots(state, _LONG_RUN)
    assert set(assembled) == {str(step.step_id) for step in recorded_steps}
    reconstructed = reconstructed_snapshots(files)
    assert reconstructed == assembled
    first, last = str(recorded_steps[0].step_id), str(recorded_steps[-1].step_id)
    assert reconstructed[first]["retained_turns"] == []
    last_retained = reconstructed[last]["retained_turns"]
    assert isinstance(last_retained, list)
    assert [turn["step_id"] for turn in last_retained if isinstance(turn, dict)] == [
        str(step.step_id) for step in recorded_steps[:-1]
    ]

    infer_operations = [
        operation
        for operation in state.operations.operations
        if str(operation.request.name) == "model.infer"
    ]
    recorded_arguments = [
        {
            "parser_version": operation.request.model_dump(mode="json")[
                "arguments"
            ].get("parser_version")
        }
        for operation in sorted(
            infer_operations, key=lambda operation: float(operation.requested_at)
        )
    ]
    prompts = _jsonl_rows(files, "canonical/prompts.jsonl")
    assert len(prompts) == len(infer_operations)
    assert all(set(row) == _PROMPT_INDEX_KEYS for row in prompts)
    assert [row["step_id"] for row in prompts] == [
        str(step.step_id) for step in recorded_steps
    ]

    file_events = _jsonl_rows(files, "canonical/file_events.jsonl")
    assert [
        event["step_id"]
        for event in file_events
        if event["path"] == "workspace/changed.txt"
    ] == [str(written_step.step_id)]
    steps_rows = _jsonl_rows(files, "canonical/steps.jsonl")
    assert all(set(row) == _STEP_RECORD_KEYS for row in steps_rows)
    assert {row["step_id"]: row["workspace_changed"] for row in steps_rows} == {
        str(step.step_id): str(step.step_id)
        in {event["step_id"] for event in file_events}
        for step in own_steps
    }

    operations_rows = _jsonl_rows(files, "canonical/operations.jsonl")
    assert [
        row["request"]["arguments"]
        for row in operations_rows
        if row["request"]["name"] == "model.infer"
    ] == recorded_arguments
    completions = _jsonl_rows(files, "canonical/completions.jsonl")
    assert [row["request"]["arguments"] for row in completions] == recorded_arguments
    chat_entries = _jsonl_rows(files, "canonical/chat.jsonl")
    assert [
        row["request"]["arguments"]
        for row in chat_entries
        if row.get("source") == "assistant"
    ] == recorded_arguments

    listed_files = manifest["files"]
    assert isinstance(listed_files, list)
    manifest_files = {
        str(row["path"]): row for row in listed_files if isinstance(row, dict)
    }
    assert set(manifest_files) == set(files) - {"manifest.json"}
    for path, line_count in (
        (STEP_PROMPTS_MEMBER, len(lines)),
        (PROMPT_DEFINITIONS_MEMBER, len(fronts)),
    ):
        listed = manifest_files[path]
        assert listed["byte_size"] == len(files[path])
        assert listed["sha256"] == hashlib.sha256(files[path]).hexdigest()
        assert listed["record_count"] == line_count
    assert manifest["known_missing"] == _KNOWN_MISSING


def test_trajectory_export_large_prompt_is_not_embedded_six_times() -> None:
    job = long_context(
        runs=1,
        steps_per_run=2,
        messages_per_run=2,
    )
    state, _digest = with_second_front(
        job.state,
        _LONG_RUN,
        from_index=0,
        static_prompt_content=_LARGE_STATIC_PROMPT,
    )
    files = _exported(state)
    needle = _LARGE_STATIC_PROMPT.encode("utf-8")
    projection_paths = (
        "canonical/prompts.jsonl",
        "canonical/operations.jsonl",
        "canonical/steps.jsonl",
        "canonical/chat.jsonl",
        "canonical/completions.jsonl",
        "canonical/context.json",
    )
    assert {
        path: files[path].count(needle) for path in projection_paths
    } == dict.fromkeys(projection_paths, 0)
    assert {
        path: files[path].count(needle)
        for path in (PROMPT_DEFINITIONS_MEMBER, STEP_PROMPTS_MEMBER)
    } == {PROMPT_DEFINITIONS_MEMBER: 1, STEP_PROMPTS_MEMBER: 0}
    assert [
        snapshot["static_prompt_content"]
        for snapshot in reconstructed_snapshots(files).values()
    ] == [_LARGE_STATIC_PROMPT] * 2


def test_a_window_jump_stores_a_second_front() -> None:
    """Scenario a-window-jump-names-a-second-front."""

    job = long_context(
        runs=1,
        steps_per_run=6,
        messages_per_run=2,
    )
    state, second_digest = with_second_front(job.state, _LONG_RUN, from_index=3)
    files = _exported(state)

    lines = step_prompt_lines(files)
    first_digest = lines[0]["definition_digest"]
    assert [line["definition_digest"] for line in lines] == [
        first_digest if index < 3 else second_digest for index in range(len(lines))
    ]
    definition_rows = _jsonl_rows(files, PROMPT_DEFINITIONS_MEMBER)
    assert [row["definition_digest"] for row in definition_rows] == sorted(
        [str(first_digest), second_digest]
    )
    fronts = prompt_definitions(files)
    assert fronts[second_digest]["static_prompt_content"] == SECOND_STATIC_PROMPT

    reconstructed = reconstructed_snapshots(files)
    assert reconstructed == _assembled_snapshots(state, _LONG_RUN)
    assert len(reconstructed) == len(lines)
    for line in lines:
        retained = reconstructed[str(line["step_id"])]["retained_turns"]
        assert isinstance(retained, list)
        assert [turn["definition"] for turn in retained] == [
            fronts[str(line["definition_digest"])],
            *([None] * (len(retained) - 1)),
        ][: len(retained)]


def test_a_step_that_left_no_turn_has_a_null_turn() -> None:
    """TET-A-STEP-THAT-LEFT-NO-TURN-SAYS-SO: a summarized and a compression Step."""

    job = long_context(
        runs=1,
        steps_per_run=7,
        messages_per_run=2,
    )
    own_steps = job.state.steps_of(_LONG_RUN)
    compression = own_steps[4]
    state = as_compression_step(
        summarized_through(job.state, _LONG_RUN, step_index=1),
        compression.step_id,
    )
    files = _exported(state)

    lines = step_prompt_lines(files)
    turn_bearing = [
        str(entry.step.step_id)
        for entry in recorded_run_history(_LONG_RUN, state)
        if entry.turn is not None
    ]
    assert [line["step_id"] for line in lines if line["turn"] is not None] == (
        turn_bearing
    )
    without_turn = [line for line in lines if line["turn"] is None]
    assert [line["step_id"] for line in without_turn] == [
        str(step.step_id) for step in (own_steps[0], own_steps[1], compression)
    ]
    for line in without_turn:
        record = state.step_prompts.get(StepId(str(line["step_id"])))
        assert record is not None
        snapshot = line["snapshot"]
        assert isinstance(snapshot, dict)
        assert snapshot["current_mailbox_content"] == record.turn.mailbox_content
        assert snapshot["current_step_index"] == line["step_index"]

    reconstructed = reconstructed_snapshots(files)
    assert reconstructed == _assembled_snapshots(state, _LONG_RUN)
    last_retained = reconstructed[str(own_steps[-1].step_id)]["retained_turns"]
    assert isinstance(last_retained, list)
    assert [turn["step_id"] for turn in last_retained] == [
        step_id for step_id in turn_bearing if step_id != str(own_steps[-1].step_id)
    ]


def test_trajectory_export_counts_every_provider_call_a_run_made() -> None:
    """FAILED-USAGE-006/007: every provider call a Run made is counted."""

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
    state = _state_with_operations_and_no_channel(run_id, (succeeded, failed))

    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id="context-1",
    )

    usage = json.loads(files["canonical/usage.json"])
    assert usage["input_tokens"] == 30
    assert usage["output_tokens"] == 15
    assert usage["request_count"] == 3
    completions = _jsonl_rows(files, "canonical/completions.jsonl")
    by_operation = {row["operation_id"]: row for row in completions}
    assert by_operation["op-failed"]["response"] is None
    assert by_operation["op-failed"]["usage"]["input_tokens"] == 20
    prior_attempts = by_operation["op-failed"]["prior_attempts"]
    assert isinstance(prior_attempts, list)
    assert [row["code"] for row in prior_attempts] == ["empty_completion"]
    assert by_operation["op-succeeded"]["usage"]["input_tokens"] == 10
    assert by_operation["op-succeeded"]["prior_attempts"] == []


def test_trajectory_export_context_usage_covers_every_context_inference() -> None:
    """All executions in one Context contribute to the exported usage and Steps."""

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
    parent = _state_with_operations_and_no_channel(
        parent_id,
        (parent_op,),
        steps=(_settled_step(step_id="step-parent", run_id=parent_id, index=0),),
    )
    child = _state_with_operations_and_no_channel(
        child_id,
        (child_op,),
        steps=(_settled_step(step_id="step-child", run_id=child_id, index=1),),
    )
    state = parent.model_copy(
        update={
            "runs": parent.runs + child.runs,
            "steps": parent.steps + child.steps,
            "operations": OperationState(operations=(parent_op, child_op)),
        }
    )

    files, _manifest = trajectory.build_trajectory_files(
        state=state,
        context_id="context-1",
    )

    usage = json.loads(files["canonical/usage.json"])
    assert usage["input_tokens"] == 30
    assert usage["request_count"] == 2
    assert usage["step_count"] == 2
    steps = _jsonl_rows(files, "canonical/steps.jsonl")
    assert [row["step_id"] for row in steps] == ["step-parent", "step-child"]


def test_trajectory_prompt_history_spans_every_context_execution() -> None:
    state = long_context(runs=2, steps_per_run=3, messages_per_run=1).state
    files, _manifest = trajectory.build_trajectory_files(
        state=state, context_id=str(LONG_CONTEXT_ID)
    )
    expected = {
        str(step.step_id): prompt.model_dump(mode="json")
        for step in state.steps
        for prompt in (assemble_recorded_prompt(step.step_id, state),)
        if prompt is not None
    }
    assert reconstructed_snapshots(files) == expected


def _recorded_manifest(
    name: str, *, at: float, level: AblationLevel
) -> trajectory.RecordedRunManifest:
    return trajectory.RecordedRunManifest(
        message_id=MessageId(name),
        recorded_at=OccurredAt(at),
        manifest=project_run_manifest(AblationPolicy(level=level), _BOUNDS),
    )


_BOUNDS = RunContextBounds(
    observation_window=3, observation_window_ceiling=9, context_window=128_000
)


def test_the_manifest_names_every_configuration_the_context_ran_under() -> None:
    state = long_context(runs=1, steps_per_run=3, messages_per_run=0).state
    starts = sorted(float(step.started_at) for step in state.steps)
    assert len(starts) == 3
    superseded = _recorded_manifest("superseded", at=0.0, level=AblationLevel.FULL)
    transcript = _recorded_manifest(
        "transcript", at=starts[0] - 1.0, level=AblationLevel.MINUS_N
    )
    restarted = _recorded_manifest(
        "restarted", at=starts[1] - 1.0, level=AblationLevel.MINUS_L
    )
    later = _recorded_manifest(
        "later", at=starts[-1] + 1.0, level=AblationLevel.MINUS_W
    )

    _files, manifest = trajectory.build_trajectory_files(
        state=state,
        context_id=str(LONG_CONTEXT_ID),
        run_manifests=(later, restarted, superseded, transcript),
    )

    assert manifest["run_manifests"] == [
        {
            "recorded_at": starts[0] - 1.0,
            **project_run_manifest(
                AblationPolicy(level=AblationLevel.MINUS_N), _BOUNDS
            ).model_dump(mode="json"),
        },
        {
            "recorded_at": starts[1] - 1.0,
            **project_run_manifest(
                AblationPolicy(level=AblationLevel.MINUS_L), _BOUNDS
            ).model_dump(mode="json"),
        },
    ]
    assert [entry["level"] for entry in manifest["run_manifests"]] == [
        "minus_n",
        "minus_l",
    ]
    assert manifest["run_manifests"][0]["namespace_persistence"] is False
    assert manifest["run_manifests"][0]["observation_window"] == 3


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
