"""Native Context-owned declarations and exact Run wake identities."""

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    CodeActionSpec,
    EventSubscription,
    EventSubscriptionOrigin,
    FilesystemWatchSource,
    FireOrdinal,
    MsgActionSpec,
    RuntimeEventSourceSpec,
    SubscriptionId,
    TimerAtSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.events.models import EventState, EventSubscriptionRecord
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.reduced_message import finish_context_message
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    SchedulePurpose,
    ScheduleRecord,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.wait import MessageMatch, MessageWorkWait
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.messaging.command import CommandDefinition
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.commands import (
    CancelRun,
    RecordStepExit,
    RunContinue,
    RunReturn,
    RunTransition,
    RunWait,
    StartRun,
    StartStep,
)
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.special_requests import (
    RUN_COMPRESSION_REQUESTED,
    RunCompressionRequested,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    ScheduleId,
    SchemaVersion,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import JsonValue

from helpers.context_definitions import context_commands, context_message_registry
from helpers.context_execution import bind_responsible, read_responsible
from helpers.conversation_state import (
    numbered_in_order,
    validated_conversation_state,
)
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context

CONTEXT_ID = ContextId("research")
RUN_ID = RunId("first")
STEP_ID = StepId("step")
OTHER_RUN_ID = RunId("prior")
OTHER_STEP_ID = StepId("prior-step")
SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


def delivery(
    message_id: str,
    *,
    wake_eligible: bool,
    position: int,
    phase: RunInboxDeliveryPhase = RunInboxDeliveryPhase.PENDING,
    name: MessageName = MESSAGE_POSTED,
    run_id: RunId = RUN_ID,
) -> tuple[RunInboxFrame, RunInboxDelivery]:
    if name == MESSAGE_POSTED:
        payload = MessagePosted(
            channel_id=ChannelId("fixture-channel"),
            sender_endpoint_id=context_endpoint_id(CONTEXT_ID),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=message_id),
            attachments=(),
            origin=None
            if wake_eligible
            else CommunicationOrigin(
                context_id=CONTEXT_ID, run_id=run_id, step_id=STEP_ID
            ),
        ).model_dump(mode="json")
    elif name == STEP_REPORT:
        payload = StepReport(
            context_id=CONTEXT_ID,
            run_id=run_id,
            step_id=STEP_ID,
            index=StepSeq(0),
            mode=StepMode.NORMAL,
            outcome=StepReportOutcome.COMPLETED,
            text_output=message_id if wake_eligible else "",
        ).model_dump(mode="json")
    elif name == RUN_COMPRESSION_REQUESTED:
        payload = RunCompressionRequested(
            context_id=CONTEXT_ID,
            run_id=run_id,
            plan=CodeHistoryCompactionPlan(
                mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
                source_characters=0,
                source_step_range=CodeHistorySourceRange(
                    start_step_index=StepSeq(0), end_step_index=StepSeq(0)
                ),
                keep_steps=0,
            ),
        ).model_dump(mode="json")
    else:
        payload = {}
    return (
        RunInboxFrame(
            message_id=MessageId(message_id),
            schema_version=SchemaVersion(1),
            meta=MessageMeta(
                id=MessageId(message_id),
                name=name,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId(f"context:{CONTEXT_ID}"),
                ),
                at=OccurredAt(4.0),
            ),
            payload=payload,
        ),
        RunInboxDelivery(
            run_id=run_id,
            message_id=MessageId(message_id),
            position=LogPosition(position),
            phase=phase,
        ),
    )


def inbox(*entries: tuple[RunInboxFrame, RunInboxDelivery]) -> RunInboxState:
    return RunInboxState(
        frames=tuple(frame for frame, _ in entries),
        deliveries=tuple(row for _, row in entries),
    )


def wait_registration(run_id: RunId = RUN_ID) -> WorkWaitRegistration:
    return WorkWaitRegistration(
        run_id=run_id,
        registration_id=MessageId("wait-registration"),
        registration_position=LogPosition(5),
        wait=MessageWorkWait(
            matches=(
                MessageMatch(
                    cel_condition=CelCondition(
                        expression='message.meta.name == "communication.message_posted"',
                    )
                ),
            )
        ),
    )


def work_item(
    context_id: ContextId = CONTEXT_ID,
    *,
    phase: WorkPhase = WorkPhase.ACTIVE,
    wait: WorkWaitRegistration | None = None,
    name: str = "wait-for-reply",
) -> WorkItemRecord:
    return WorkItemRecord(
        work_item_id=WorkItemId(name),
        context_id=context_id,
        goal="wait for a reply",
        phase=phase,
        active_wait=wait,
    )


def subscription(
    *,
    owner: ContextId = CONTEXT_ID,
    registered_by: RunId | None = RUN_ID,
    action: MsgActionSpec | CodeActionSpec | None = None,
    source: RuntimeEventSourceSpec | None = None,
    filesystem_source: FilesystemWatchSource | None = None,
    cancelled: bool = False,
    fire_count: int = 0,
) -> EventState:
    return EventState(
        subscriptions=(
            EventSubscriptionRecord(
                subscription=EventSubscription(
                    filesystem_source=filesystem_source,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("subscription-1"),
                    owner_context_id=owner,
                    registered_by_run_id=registered_by,
                    source=source
                    if source is not None
                    else TimerAtSource(fire_at=100.0),
                    action=action if action is not None else MsgActionSpec(text="ping"),
                ),
                registered_message_id=MessageId("subscription-registered"),
                cancelled=cancelled,
                fire_count=fire_count,
                last_fired_message_id=MessageId("fired-1") if fire_count else None,
            ),
        )
    )


def pending_event_timer(
    subscription_id: SubscriptionId, schedule_id: ScheduleId, due_at: OccurredAt
) -> ScheduleRecord:
    return ScheduleRecord(
        schedule_id=schedule_id,
        purpose=SchedulePurpose.EVENT_TIMER,
        due_at=due_at,
        target=EventTimerTarget(
            subscription_id=subscription_id, fire_ordinal=FireOrdinal(1)
        ),
    )


def handle_operation(
    *,
    run_id: RunId = RUN_ID,
    phase: OperationPhase = OperationPhase.EXECUTING,
    through_handle: bool = True,
) -> OperationRecord:
    return tool_operation(
        operation_id="background-operation",
        tool_name="shell.spawn",
        run_id=run_id,
        step_id=STEP_ID if run_id == RUN_ID else OTHER_STEP_ID,
        phase=phase,
        arguments={"identity": {"kind": "code", "code_id": "code-1", "name": "job"}}
        if through_handle
        else {},
    )


def state_with_active_step(mode: StepMode = StepMode.NORMAL) -> ContextState:
    initial = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=CONTEXT_ID,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                goal="Research",
            ),
        )
    )
    lineage = ContextLineage(nodes=(initial.record,))
    admitted = admit_run(
        initial,
        RunInvocation(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            operation_id=OperationId("invoke"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )
    start = StartRun(
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        message_id=MessageId("started"),
        occurred_at=OccurredAt(1),
        source=SOURCE,
        opening_facts=RunOpeningFacts(),
        opening_brief_message_ids=opening_brief_message_ids(CommandId("start")),
    )
    running = admitted
    for fact in _command_definition("run.start").decision(start, admitted):
        running = reduce_fact(running, fact)
    step = StartStep(
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        step_id=STEP_ID,
        seq=StepSeq(0),
        attempt=1,
        inbox_message_ids=(),
        mode=mode,
        message_id=MessageId("step-started"),
        occurred_at=OccurredAt(2),
        source=SOURCE,
    )
    opened = running
    for fact in _command_definition("run.start_step").decision(step, running):
        opened = reduce_fact(opened, fact)
    return opened


def _command_definition(name: str) -> CommandDefinition:
    return next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == name
    )


def reduce_fact(state: ContextState, fact: Message) -> ContextState:
    reducer = next(
        item.reducer
        for item in context_message_definitions()
        if item.name == fact.meta.name
    )
    result = reducer(state, fact)
    if not isinstance(result, ContextState):
        raise TypeError("Context reducer returned another state")
    return result


def exit_command(
    *,
    execution: StepExecutionRecord | None = None,
    transition: RunTransition | None = None,
    failed: bool = False,
) -> RecordStepExit:
    selected_transition = RunWait(message_ids=()) if transition is None else transition
    output = StepOutput(
        value=selected_transition.value
        if isinstance(selected_transition, RunReturn)
        else None
    )
    recorded_execution = (
        execution.model_copy(update={"execution_result": output})
        if execution is not None and isinstance(selected_transition, RunReturn)
        else execution
    )
    terminal = (
        StepTerminal(
            kind=StepTerminalKind.FAILED,
            output=None,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="agent code failed"),
                agent_sentence="agent code failed",
                location="agent_code:14",
            ),
            failure_origin=StepFailureOrigin.LIVE,
            execution_result=recorded_execution.execution_result
            if recorded_execution is not None
            else None,
        )
        if failed
        else StepTerminal(kind=StepTerminalKind.COMPLETED, output=output, error=None)
    )
    return RecordStepExit(
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        step_id=STEP_ID,
        attempt=1,
        terminal=terminal,
        transition=selected_transition,
        execution=recorded_execution,
        message_id=MessageId("exited"),
        occurred_at=OccurredAt(6),
        source=SOURCE,
    )


def continue_exit(
    *, execution: StepExecutionRecord | None = None, failed: bool = False
) -> RecordStepExit:
    return exit_command(execution=execution, transition=RunContinue(), failed=failed)


def recorded_step_batch(
    command: RecordStepExit,
    state: ContextState,
    operations: OperationState | None = None,
) -> tuple[Message, ...]:
    current = (
        state
        if operations is None
        else state.model_copy(update={"operations": operations})
    )
    return _command_definition("run.record_step_exit").decision(command, current)


def project_context_batch(
    state: ContextState,
    batch: tuple[Message, ...],
    *,
    definitions: EffectiveMessageDefinitionRegistry | None = None,
) -> ContextState:
    definitions = definitions or context_message_registry()
    current = state
    for offset, fact in enumerate(batch, start=1):
        definition = definitions.resolve_current(fact.meta.name)
        positioned = finish_context_message(
            definition.reducer(current, fact),
            position=LogPosition(int(state.log_position) + offset),
            schema_version=definition.schema_version,
            message=fact,
            definitions=definitions,
        )
        if not isinstance(positioned, ContextState):
            raise TypeError("Context projection returned another state")
        current = positioned
    return current.model_copy(
        update={"log_position": LogPosition(int(state.log_position) + len(batch))}
    )


def cancelling(state: ContextState) -> ContextState:
    command = CancelRun(
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        message_id=MessageId("cancel-requested"),
        occurred_at=OccurredAt(5),
        source=SOURCE,
    )
    return project_context_batch(
        state, _command_definition("run.cancel").decision(command, state)
    )


def tool_call(
    invocation_key: str,
    tool_name: str,
    args: JsonValue,
    *,
    result: JsonValue = None,
    error: str | None = None,
) -> ToolCallRecord:
    return ToolCallRecord(
        tool_name=tool_name,
        invocation_key=invocation_key,
        args=args,
        result=result,
        duration_ms=1.0,
        error=error,
    )


def execution_record(
    *,
    text_output: str | StepTextOutput = "",
    tool_calls: tuple[ToolCallRecord, ...] = (),
    value: PythonValueRef | None = None,
) -> StepExecutionRecord:
    return StepExecutionRecord(
        execution_ms=0.0,
        canonical_code="await suspend()",
        runtime_context=runtime_context(
            context_id=CONTEXT_ID, run_id=RUN_ID, step_id=STEP_ID
        ),
        execution_result=StepOutput(value=value),
        tool_calls=tool_calls,
        text_output=StepTextOutput(
            display=text_output, total_characters=len(text_output)
        )
        if isinstance(text_output, str)
        else text_output,
    )


def tool_operation(
    *,
    operation_id: str,
    tool_name: str,
    run_id: RunId = RUN_ID,
    step_id: StepId = STEP_ID,
    phase: OperationPhase = OperationPhase.SETTLED,
    arguments: JsonValue = None,
    result_value: JsonValue = None,
    syscall_name: SyscallName | None = None,
) -> OperationRecord:
    settled = phase is OperationPhase.SETTLED
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(operation_id),
        context_id=CONTEXT_ID,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=syscall_name or SyscallName(tool_name),
            result_authority=MessageAuthority.RUNTIME,
            arguments={} if arguments is None else arguments,
        ),
        request_message_id=MessageId(f"{operation_id}:request"),
        requested_at=OccurredAt(3),
        deadline_at=OccurredAt(30),
        phase=phase,
        outcome=OperationOutcome.SUCCEEDED if settled else None,
        terminal_message_id=MessageId(f"{operation_id}:done") if settled else None,
        terminal_at=OccurredAt(4) if settled else None,
        result=SyscallResult(value=result_value) if settled else None,
    )


def state_with_prior_run(mode: StepMode = StepMode.NORMAL) -> ContextState:
    """A legal closed invocation beside the currently executing Run."""
    state = state_with_active_step(mode)
    run = state.run(RUN_ID)
    prior_run = run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={
                    "run_id": OTHER_RUN_ID,
                    "operation_id": OperationId("prior-invoke"),
                }
            ),
            "phase": RunPhase.SUCCEEDED,
            "step_ids": (OTHER_STEP_ID,),
            "started_at": OccurredAt(0),
            "settled_at": OccurredAt(1),
            "transition_message_id": MessageId("prior-ended"),
            "transitioned_at": OccurredAt(1),
        }
    )
    prior_step = state.step(STEP_ID).model_copy(
        update={
            "run_id": OTHER_RUN_ID,
            "step_id": OTHER_STEP_ID,
            "started_message_id": MessageId("prior-started"),
            "started_at": OccurredAt(0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=python_value_ref("prior-return")),
                error=None,
            ),
            "terminal_message_id": MessageId("prior-ended"),
            "terminal_at": OccurredAt(1),
        }
    )
    return validated_conversation_state(
        state,
        {
            "runs": (prior_run, *state.runs),
            "steps": numbered_in_order((prior_step, *state.steps)),
        },
    )
