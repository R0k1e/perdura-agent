"""Recorded native Context history shared by export and read-model tests.

Runs share the Context operator Channel and own independent Steps and prompts.
Only the newest Run is active; older Runs have settled.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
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
from perdura.abi.notice.agent_context import (
    AgentDataPlaneFunction,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneVariable,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall, UsageMetrics
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import ChannelReadCursor, CommunicationState
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.conversation_lineage import (
    ConversationHead,
    ConversationLineage,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
)
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    ErrorCategory,
    StepError,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionState
from perdura.kernel.execution.step_prompt_record import (
    definition_segment_digest,
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.inbox.models import InboxEntry, InboxState
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.models import (
    RunInvocation,
    RunNameEntry,
    RunRecord,
)
from perdura.kernel.run.name_record import RunNameRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.messages import SYSCALL_REQUESTED, SyscallRequested
from perdura.primitive.identities import (
    ChannelId,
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
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)

from helpers.communication_state import (
    merge_communication_states,
    operator_channel_state,
    with_messages,
)
from helpers.runtime_context import runtime_context

LONG_CONTEXT_ID = ContextId("long-context")
MODEL_ID = "model-recorded"
_MESSAGE_POSTED = parse_message_name("communication.message_posted")
_STATIC_PROMPT = '{"base_instructions":["Be exact.","Cite what you read."]}'


def _run_id(run_index: int) -> RunId:
    return RunId(f"run-{run_index}")


def _step_id(run_id: RunId, step_index: int) -> StepId:
    return StepId(f"{run_id}:step-{step_index}")


def _context_record() -> ContextRecord:
    return ContextRecord(
        context_id=LONG_CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Long Context",
        instructions="Write the long report",
        responsible_endpoint_id=context_endpoint_id(LONG_CONTEXT_ID),
    )


def _run(run_index: int, *, phase: RunPhase) -> RunRecord:
    run_id = _run_id(run_index)
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=LONG_CONTEXT_ID,
            run_id=run_id,
            operation_id=OperationId(f"{run_id}:admission"),
        ),
        responsible_endpoint_id=context_endpoint_id(LONG_CONTEXT_ID),
        driver=LlmDriverSpec(
            kind=DriverKind.LLM, model_id=MODEL_ID, description="Work"
        ),
        configuration=resolve_context(ContextLineage(nodes=(_context_record(),))),
        phase=phase,
        attempt=AttemptOrdinal(1),
        admitted_message_id=MessageId(f"{run_id}:admitted"),
        admitted_at=OccurredAt(1),
        transition_message_id=MessageId(f"{run_id}:transitioned"),
        transitioned_at=OccurredAt(2),
        started_at=OccurredAt(2),
        settled_at=OccurredAt(9000) if phase is RunPhase.SUCCEEDED else None,
        system_recovery_ceiling=3,
    )


def _observation(step_index: int) -> AgentDataPlaneNamespaceObservation:
    """A namespace that grows, rewrites, drops and re-creates names over time."""

    live = [index for index in range(step_index % 7 + 1) if index != 3]
    return AgentDataPlaneNamespaceObservation(
        read_public_paths=tuple(
            f"value_{index}" for index in live if (index + step_index) % 2 == 0
        ),
        functions=tuple(
            AgentDataPlaneFunction(
                public_path=f"fn_{index}",
                signature=f"fn_{index}(frame) -> frame",
                documentation_summary="Transform one frame.",
                is_coroutine=False,
                created_step_id=StepId("step-0"),
                last_modified_step_id=StepId("step-0"),
            )
            for index in range(step_index % 3)
        ),
        handles=(),
        variables=tuple(
            AgentDataPlaneVariable(
                public_path=f"value_{index}",
                value_type="DataFrame" if index % 2 else "int",
                bounded_value_excerpt=f"value {index} at step {step_index // 2}",
                estimated_bytes=1_024 * (index + 1),
            )
            for index in live
        ),
        variable_memory_total_bytes=1_024 * sum(index + 1 for index in live),
    )


def _snapshot(run_id: RunId, step_index: int, *, seq: int) -> AgentPromptSnapshot:
    observation = _observation(step_index)
    sections = (
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.VARIABLES,
            title="Variables",
            body="\n".join(
                f"{variable.public_path}: {variable.value_type}"
                for variable in observation.variables
            ),
            placement=SectionPlacement.STATE,
        ),
    )
    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=_STATIC_PROMPT,
        context_prefix=ContextPrefix(
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Run",
                    body=f'{{"description":"Work on {run_id}"}}',
                    placement=SectionPlacement.DEFINITION,
                ),
            ),
        ),
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            sections=sections,
            step_index=StepSeq(seq),
            full_reason=FullStateReason.NO_ANCHOR,
            full_sections=sections,
        ),
        retained_turns=(),
        current_mailbox_content=f'{{"text":"turn {step_index} of {run_id}"}}',
        observations_content=(
            "" if step_index == 0 else f"observed {step_index - 1} " * 20
        ),
        current_inbox_message_ids=(MessageId(f"{run_id}:inbox-{step_index}"),),
        current_step_index=StepSeq(seq),
        timezone_policy=TimezonePolicy(),
        namespace_observation=observation,
        current_visible_messages=(),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=DashboardAssemblyFacts(
            work_items=(),
            skills=(),
            instruction_files=(),
            code_history=CodeHistoryState(),
        ),
    )


def _completion(run_id: RunId, step_index: int) -> ModelCompletion:
    return ModelCompletion(
        content=f"Working on {run_id}.",
        finish_reason="tool_calls",
        tool_calls=(
            ModelToolCall(
                call_id=f"{run_id}:call-{step_index}",
                name="execute_python",
                arguments={"code": f"step_{step_index}()"},
            ),
        ),
        usage=UsageMetrics(
            input_tokens=1_000 + 37 * step_index,
            cached_input_tokens=800 + 11 * step_index,
            cache_write_input_tokens=5,
            output_tokens=40 + step_index % 9,
            total_tokens=1_040 + 37 * step_index + step_index % 9,
        ),
    )


def _decision(
    run_id: RunId,
    step_index: int,
    *,
    requested_at: float,
    settled: bool,
) -> OperationRecord:
    step_id = _step_id(run_id, step_index)
    operation = OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(
            derive_operation_id(
                step_id=str(step_id),
                operation_ordinal=DECISION_OPERATION_ORDINAL,
            )
        ),
        context_id=LONG_CONTEXT_ID,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=SyscallName("model.infer"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "driver": {
                    "kind": "llm",
                    "model_id": MODEL_ID,
                    "description": "Work",
                },
                "parser_version": "execute-python-tool-v1",
            },
        ),
        request_message_id=MessageId(f"{step_id}:decision:requested"),
        requested_at=OccurredAt(requested_at),
        deadline_at=OccurredAt(requested_at + 60.0),
        phase=OperationPhase.REQUEST_COMMITTED,
    )
    if not settled:
        return operation
    return operation.model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId(f"{step_id}:decision:succeeded"),
            "terminal_at": OccurredAt(requested_at + 1.5),
            "result": SyscallResult(
                value=_completion(run_id, step_index).model_dump(mode="json")
            ),
        }
    )


def _tool_operation(
    run_id: RunId,
    step_index: int,
    *,
    requested_at: float,
    terminal_at: float,
    committed: tuple[MessageId, ...],
) -> OperationRecord:
    step_id = _step_id(run_id, step_index)
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"{step_id}:tool"),
        context_id=LONG_CONTEXT_ID,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=SyscallName("file.show"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"path": "report.md"},
            tool_name="file.show",
            invocation_key=f"{step_id}:call-0",
        ),
        request_message_id=MessageId(f"{step_id}:tool:requested"),
        requested_at=OccurredAt(requested_at),
        deadline_at=OccurredAt(requested_at + 60.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"{step_id}:tool:succeeded"),
        terminal_at=OccurredAt(terminal_at),
        result=SyscallResult(
            value={"shown": "report.md"},
            committed_message_ids=committed,
        ),
    )


def _posted(
    message_id: MessageId,
    *,
    channel_id: ChannelId,
    sender: str,
    run_id: RunId,
    at: float,
    text: str | None = None,
    reply_to: MessageId | None = None,
    request_run_id: RunId | None = None,
    response: bool = False,
    step_id: StepId | None = None,
) -> PostedCommunicationMessage:
    if request_run_id is not None:
        content: object = InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=LONG_CONTEXT_ID,
            run_id=request_run_id,
            request=ConfirmationRequest(
                intent=InteractionIntent.CONFIRMATION,
                title="Proceed with the next section?",
                body="The draft is ready for review.",
            ),
        )
    elif response:
        content = InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=ConfirmationResponse(
                intent=InteractionIntent.CONFIRMATION,
                confirmed=True,
            ),
        )
    else:
        content = TextMessageContent(kind=MessageContentKind.TEXT, text=text or "")
    return PostedCommunicationMessage.model_validate(
        {
            "message_id": message_id,
            "channel_id": channel_id,
            "sender_endpoint_id": sender,
            "content": content,
            "attachments": (),
            "reply_to": reply_to,
            "occurred_at": at,
            "origin": CommunicationOrigin(
                context_id=LONG_CONTEXT_ID,
                run_id=run_id,
                step_id=step_id or _step_id(run_id, 0),
            )
            if sender == context_endpoint_id(LONG_CONTEXT_ID)
            else None,
        }
    )


def _log_message(posted: PostedCommunicationMessage) -> Message:
    return Message(
        meta=MessageMeta(
            id=posted.message_id,
            name=_MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("communication"),
            ),
            at=posted.occurred_at,
        ),
        data=MessagePosted(
            channel_id=posted.channel_id,
            sender_endpoint_id=posted.sender_endpoint_id,
            content=posted.content,
            attachments=posted.attachments,
            origin=posted.origin,
        ),
    )


def _request_message(
    operation: OperationRecord,
    *,
    snapshot: AgentPromptSnapshot,
) -> Message:
    """The `syscall.requested` Message one decision committed."""

    if not isinstance(operation.origin, StepOperationOrigin):
        raise ValueError("A model decision must belong to a Step")
    step_id = operation.origin.step_id
    definition = recorded_definition_segment(snapshot)
    return Message(
        meta=MessageMeta(
            id=operation.request_message_id,
            name=SYSCALL_REQUESTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:syscall"),
            ),
            at=operation.requested_at,
        ),
        data=SyscallRequested(
            host_handle_source_operation_id=None,
            operation_id=operation.operation_id,
            context_id=operation.context_id,
            run_id=operation.run_id,
            origin=operation.origin,
            request=operation.request,
            deadline_at=operation.deadline_at,
            prompt=derive_step_prompt_record(snapshot, step_id=step_id),
            definition=(
                None if definition is None else definition.model_dump(mode="json")
            ),
        ),
    )


@dataclass(frozen=True)
class LongContext:
    """One recorded Context and every log Message a history read may ask for."""

    state: ContextState
    log: Mapping[MessageId, Message]


def long_context(
    *,
    runs: int,
    steps_per_run: int,
    messages_per_run: int,
) -> LongContext:
    """Build the Context: `runs` Runs of `steps_per_run` Steps each.

    Every Run uses the current producer. Earlier Runs have settled and the
    newest Run owns the only active Step.
    """

    if runs < 1 or steps_per_run < 1 or messages_per_run < 0:
        raise ValueError(
            "History requires positive Runs and Steps and nonnegative Messages"
        )
    run_records: list[RunRecord] = []
    steps: list[StepProjection] = []
    operations: list[OperationRecord] = []
    prompt_records = []
    definitions = PromptDefinitionState()
    communication_slices: list[CommunicationState] = []
    posted: list[PostedCommunicationMessage] = []
    cursors: list[ChannelReadCursor] = []
    work_items: list[WorkItemRecord] = []
    log: dict[MessageId, Message] = {}
    for run_index in range(runs):
        run_id = _run_id(run_index)
        ended = run_index < runs - 1
        run_records.append(
            _run(
                run_index,
                phase=RunPhase.SUCCEEDED if ended else RunPhase.RUNNING,
            )
        )
        dashboard = dashboard_endpoint_id(str(LONG_CONTEXT_ID))
        endpoint = context_endpoint_id(LONG_CONTEXT_ID)
        channel_id = operator_channel_id(LONG_CONTEXT_ID)
        if run_index == 0:
            communication_slices.append(operator_channel_state(str(LONG_CONTEXT_ID)))
        run_messages: list[PostedCommunicationMessage] = []
        for message_index in range(messages_per_run):
            message_id = MessageId(f"{run_id}:message-{message_index}")
            at = 10.0 + message_index
            if message_index % 11 == 5:
                message = _posted(
                    message_id,
                    channel_id=channel_id,
                    run_id=run_id,
                    sender=endpoint,
                    at=at,
                    request_run_id=run_id,
                )
            elif message_index % 11 == 6:
                message = _posted(
                    message_id,
                    channel_id=channel_id,
                    run_id=run_id,
                    sender=dashboard,
                    at=at,
                    response=True,
                    reply_to=MessageId(f"{run_id}:message-{message_index - 1}"),
                )
            else:
                message = _posted(
                    message_id,
                    channel_id=channel_id,
                    run_id=run_id,
                    sender=endpoint if message_index % 2 else dashboard,
                    at=at,
                    text=f"note {message_index} for {run_id}",
                    reply_to=(
                        MessageId(f"{run_id}:message-{message_index - 2}")
                        if message_index % 4 == 3
                        else None
                    ),
                )
            run_messages.append(message)
        # A trailing request nobody answered, so the Run has pending attention
        # unless it has ended.
        run_messages.append(
            _posted(
                MessageId(f"{run_id}:message-pending"),
                channel_id=channel_id,
                run_id=run_id,
                sender=endpoint,
                at=10.0 + messages_per_run,
                request_run_id=run_id,
            )
        )
        posted.extend(run_messages)
        for message in run_messages:
            log[message.message_id] = _log_message(message)
        if len(run_messages) > 2:
            cursors.append(
                ChannelReadCursor(
                    channel_id=channel_id,
                    reader_endpoint_id=dashboard,
                    through_message_id=run_messages[len(run_messages) // 3].message_id,
                    through_index=len(posted)
                    - len(run_messages)
                    + len(run_messages) // 3,
                )
            )
        work_item_id = WorkItemId(f"work:{run_id}")
        work_items.append(
            WorkItemRecord(
                work_item_id=work_item_id,
                context_id=LONG_CONTEXT_ID,
                created_by_run_id=run_id,
                created_from_step_id=_step_id(run_id, 0),
                goal=f"Finish {run_id}",
                phase=WorkPhase.ACTIVE,
            )
        )
        for step_index in range(steps_per_run):
            seq = len(steps)
            step_id = _step_id(run_id, step_index)
            started_at = 100.0 * (step_index + 1) + run_index
            newest = step_index == steps_per_run - 1
            in_progress = newest and not ended
            wake: tuple[MessageId, ...] = (
                ()
                if step_index == 0
                else (
                    run_messages[step_index % len(run_messages)].message_id,
                    MessageId(f"{run_id}:absent-wake-{step_index}"),
                )
            )
            execution = (
                None
                if in_progress
                else StepExecutionRecord(
                    canonical_code=f"step_{step_index}()",
                    intent_summary=f"Advance {run_id} at {step_index}",
                    runtime_context=runtime_context(
                        step_index=seq,
                        context_id=LONG_CONTEXT_ID,
                        run_id=run_id,
                        step_id=step_id,
                    ),
                    execution_result=(
                        None if step_index % 5 == 4 else StepOutput(value=None)
                    ),
                    text_output=f"output {step_index}",
                    execution_ms=12.5 + step_index,
                    tool_calls=(
                        ToolCallRecord(
                            tool_name="file.show",
                            invocation_key=f"{step_id}:call-0",
                            args={"path": "report.md"},
                            result={"shown": "report.md"},
                            duration_ms=3.0 + step_index % 4,
                            source_line=1,
                        ),
                    ),
                )
            )
            terminal = None
            if not in_progress:
                terminal = (
                    StepTerminal(
                        kind=StepTerminalKind.ERROR,
                        output=None,
                        error=StepError(
                            category=ErrorCategory.EXECUTION_FAILED,
                            developer=DeveloperDiagnostic(
                                summary=f"step {step_index} raised"
                            ),
                            agent_sentence=f"step {step_index} raised",
                            location="<agent>:1",
                        ),
                    )
                    if step_index % 5 == 4
                    else StepTerminal(
                        kind=StepTerminalKind.COMPLETED,
                        output=StepOutput(value=None),
                        error=None,
                    )
                )
            steps.append(
                StepProjection(
                    step_id=step_id,
                    context_id=LONG_CONTEXT_ID,
                    run_id=run_id,
                    seq=StepSeq(seq),
                    attempt=AttemptOrdinal(1),
                    started_message_id=MessageId(f"{step_id}:started"),
                    started_at=OccurredAt(started_at),
                    inbox_message_ids=wake,
                    wake_message_ids=wake,
                    retained_turn_window=RetainedTurnWindow.bounded(10),
                    execution=execution,
                    terminal_message_id=(
                        None if in_progress else MessageId(f"{step_id}:terminal")
                    ),
                    terminal_at=(
                        None if in_progress else OccurredAt(started_at + 50.0)
                    ),
                    terminal=terminal,
                )
            )
            if step_index % 9 == 8:
                # A Step that asked for no decision.
                continue
            decision = _decision(
                run_id,
                step_index,
                requested_at=started_at + 1.0,
                settled=not in_progress,
            )
            operations.append(decision)
            snapshot = _snapshot(run_id, step_index, seq=seq)
            record = derive_step_prompt_record(snapshot, step_id=step_id)
            prompt_records.append(record)
            definition = recorded_definition_segment(snapshot)
            digest = definition_segment_digest(definition)
            if definition is not None and digest is not None:
                definitions = definitions.recorded_if_absent(digest, definition)
            log[decision.request_message_id] = _request_message(
                decision, snapshot=snapshot
            )
            if not in_progress:
                operations.append(
                    _tool_operation(
                        run_id,
                        step_index,
                        requested_at=started_at + 5.0,
                        # Every third call outlives its Step.
                        terminal_at=started_at
                        + (80.0 if step_index % 3 == 0 else 20.0),
                        committed=(
                            (run_messages[step_index % len(run_messages)].message_id,)
                            if step_index % 4 == 1
                            else ()
                        ),
                    )
                )
    merged = merge_communication_states(*communication_slices)
    communication = with_messages(
        merged.model_copy(update={"channel_read_cursors": tuple(cursors)}),
        tuple(posted),
    )
    indexed_runs = tuple(
        run.model_copy(
            update={
                "step_ids": tuple(
                    step.step_id
                    for step in steps
                    if step.run_id == run.invocation.run_id
                )
            }
        )
        for run in run_records
    )
    state = ContextState(
        log_position=LogPosition(len(log) + 1),
        record=_context_record(),
        communication=communication,
        runs=indexed_runs,
        steps=tuple(steps),
        work=WorkState(items=tuple(work_items)),
        operations=OperationState(operations=tuple(operations)),
        step_prompts=StepPromptState(records=tuple(prompt_records)),
        prompt_definitions=definitions,
        conversation=ConversationLineage(
            head=ConversationHead(
                step_id=steps[-1].step_id,
                step_seq=steps[-1].seq,
                run_id=steps[-1].run_id,
            ),
            latest_window=steps[-1].retained_turn_window,
        ),
    )
    return LongContext(state=state, log=log)


def personal_run_naming_history(*, runs: int) -> LongContext:
    """Conversation and action wakes interleaved with long stretches of resumes."""
    fixture = long_context(runs=runs, steps_per_run=1, messages_per_run=4)
    state = fixture.state
    messages = state.communication.all_messages()
    frames = tuple(
        RunInboxFrame(
            message_id=message.message_id,
            schema_version=1,
            meta=fixture.log[message.message_id].meta,
            payload={"action": {"text": f"Action {index}"}} if index % 8 == 4 else {},
        )
        for index, message in enumerate(messages)
    )
    # Each Run has ended, so every input it answered has settled.
    settled = tuple(
        InboxEntry(
            message_id=frame.message_id,
            position=LogPosition(index + 1),
            source_context_id=LONG_CONTEXT_ID,
            source_message_id=frame.message_id,
            frame=frame,
        )
        for index, frame in enumerate(frames)
    )
    invocations: list[RunRecord] = []
    names: list[RunNameEntry] = []
    for index, run in enumerate(state.runs):
        trigger = messages[index * 5 + (3 if index % 16 == 0 else 0)]
        communication_origin = (
            RunCommunicationOrigin(
                channel_id=trigger.channel_id,
                source_context_id=LONG_CONTEXT_ID,
                message_id=trigger.message_id,
            )
            if not 7 <= index < 31 and index % 8 in {0, 1}
            else None
        )
        invocation = run.invocation.model_copy(
            update={
                "wake_message_id": frames[index * 5 + 4].message_id,
                "communication_origin": communication_origin,
            }
        )
        invocations.append(run.model_copy(update={"invocation": invocation}))
        if index % 17 in {0, 2}:
            names.append(
                RunNameEntry(
                    run_id=invocation.run_id,
                    record=RunNameRecord(
                        name=f"Recorded {index}",
                        source=RunNameSource.AUTO,
                        model_id=MODEL_ID,
                        usage=UsageMetrics(),
                    ),
                )
            )
    return LongContext(
        state=state.model_copy(
            update={
                "runs": tuple(invocations),
                "run_names": tuple(names),
                "inbox": InboxState(settled=settled),
            }
        ),
        log=fixture.log,
    )


__all__ = [
    "LONG_CONTEXT_ID",
    "MODEL_ID",
    "LongContext",
    "long_context",
    "personal_run_naming_history",
]
