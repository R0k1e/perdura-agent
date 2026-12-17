"""Project one immutable activity fact and its exact bounded associations."""

from typing import Protocol

from perdura.abi.execution.run_wait_reason import RunWaitReasonKind
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.observability import ObservedStepTerminalKind
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.abi.plugin.events import (
    EventSourceKind,
    FileEventSource,
    SubscriptionId,
    TimerEventSource,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ApprovalResponse,
    ChooseManyRequest,
    ChooseManyResponse,
    ChooseOneRequest,
    ChooseOneResponse,
    CollectInputResponse,
    CollectSecretResponse,
    ConfirmationResponse,
    InteractionRequest,
    InteractionResponse,
)
from perdura.abi.plugin.permission import PermissionRequest
from perdura.abi.tool.handle_ready import (
    CodeHandleIdentity,
    EmailConnectIdentity,
    HandlePublicIdentity,
    IMSetupIdentity,
    McpCallIdentity,
    RuntimeInstallIdentity,
    RuntimePackageIdentity,
    ShellInvocationIdentity,
    WebDownloadIdentity,
    WebRequestIdentity,
    WebSearchIdentity,
)
from perdura.app.context_result_queries import (
    published_result_view,
    recorded_result_view,
)
from perdura.app.step_failure_view import dashboard_step_error
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityApprovalSummary,
    DashboardWorkActivityAssociationAvailability,
    DashboardWorkActivityAssociations,
    DashboardWorkActivityChooseManySummary,
    DashboardWorkActivityChooseOneSummary,
    DashboardWorkActivityConfirmationSummary,
    DashboardWorkActivityCreation,
    DashboardWorkActivityEventDetail,
    DashboardWorkActivityEventFired,
    DashboardWorkActivityEventSourceRejected,
    DashboardWorkActivityGoalReturned,
    DashboardWorkActivityInputSummary,
    DashboardWorkActivityInteractionRequest,
    DashboardWorkActivityInteractionResponse,
    DashboardWorkActivityItem,
    DashboardWorkActivityMessageDetail,
    DashboardWorkActivityPlanAssociations,
    DashboardWorkActivityPlanReference,
    DashboardWorkActivityRawMessageDetail,
    DashboardWorkActivityResponseSummary,
    DashboardWorkActivityResultAssociations,
    DashboardWorkActivityResultDetail,
    DashboardWorkActivityResultReference,
    DashboardWorkActivityResultSubmission,
    DashboardWorkActivitySecretSummary,
    DashboardWorkActivityStep,
    DashboardWorkActivityStepDetail,
    DashboardWorkActivityStepOutcome,
    DashboardWorkActivityTerminal,
    DashboardWorkActivityTrigger,
    DashboardWorkActivityWait,
    DashboardWorkActivityWaitAnswer,
    DashboardWorkActivityWaitEvent,
    DashboardWorkActivityWaitHandle,
    DashboardWorkActivityWaitMessage,
    DashboardWorkActivityWaitOperation,
    DashboardWorkActivityWaitReply,
    DashboardWorkActivityWaitSubject,
    DashboardWorkActivityWaitTime,
    DashboardWorkActivityWorkChange,
)
from perdura.contracts.dashboard.contexts import DashboardContextResultView
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
)
from perdura.kernel.context.events.models import EventFired, EventSourceConditionFailed
from perdura.kernel.context.messages import (
    CONTEXT_OPENED,
    ContextOpened,
)
from perdura.kernel.context.work.condition_failure import WorkWaitConditionFailed
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_MESSAGE_PAYLOADS,
    WORK_WAIT_REGISTERED,
)
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkExecutionTrace,
    WorkStarted,
    WorkUpdated,
    WorkWaitDeadlineNoticed,
    WorkWaitRegistered,
    WorkWaitResolved,
    WorkWaitWithdrawn,
)
from perdura.kernel.context.work.publications import (
    RESULT_VERSION_PUBLISHED,
    PublishedResult,
)
from perdura.kernel.context.work.reply_refusal import WORK_WAIT_REPLY_REFUSED
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageMatch,
    MessageWorkWait,
    OperationWorkWait,
    WorkWait,
    awaited_subscription_id,
)
from perdura.kernel.execution.execution_identity import derive_step_terminal_message_id
from perdura.kernel.execution.models import StepExecutionRecord
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.run.admission_wait_facts import admission_wait_anchor
from perdura.kernel.run.commands import RunReturn, RunWait
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    StepId,
    WorkItemId,
)

_WORK_ACTIVITY_PAYLOADS = {
    name: payload_type
    for name, payload_type in WORK_MESSAGE_PAYLOADS
    if name != WORK_WAIT_REPLY_REFUSED
}


def activity_work_message_names() -> tuple[MessageName, ...]:
    return tuple(_WORK_ACTIVITY_PAYLOADS)


class ActivityFactReads(Protocol):
    async def message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...

    async def work_item_ids(
        self,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
        high_water: LogPosition,
    ) -> tuple[WorkItemId, ...] | None: ...

    def work_goal(self, work_item_id: WorkItemId) -> str | None: ...

    async def returned_run(
        self, run_id: RunId, position: LogPosition
    ) -> tuple[str, DashboardWorkActivityTrigger, bool, int]: ...

    def step_seq(self, step_id: StepId) -> int: ...

    def run_wake_message_id(self, run_id: RunId) -> MessageId | None: ...

    def event_source(
        self, event_id: SubscriptionId
    ) -> tuple[EventSourceKind, TimerEventSource | FileEventSource | None] | None: ...

    async def operation_tool_name(self, operation_id: OperationId) -> str | None: ...

    def resource_media_type(self, resource_id: ResourceId) -> str | None: ...

    def request_handling(
        self, message_id: MessageId, run_id: RunId | None
    ) -> InteractionRequestLifecycleState | None: ...


async def project_activity_fact(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    high_water: LogPosition,
    facts: ActivityFactReads,
) -> DashboardWorkActivityItem | None:
    position, schema_version, message = positioned
    if high_water < 0 or position < 1:
        raise ValueError("Activity positions must be committed nonnegative bounds")
    if position > high_water:
        return None
    # The fact port already decoded the exact current Message payload;
    # its version identifies the stored bytes, not the current typed payload.
    if type(schema_version) is not int or schema_version < 1:
        raise ValueError("Activity fact has an invalid stored schema version")
    payload = message.data
    associations = _associations(context_id)
    if message.meta.name == RESULT_VERSION_PUBLISHED and isinstance(
        payload, PublishedResult
    ):
        result = published_result_view(
            payload,
            facts.resource_media_type(payload.file.resource.resource_id),
            title=payload.title,
            work_item_id=payload.work_item_id,
        )
        reference = DashboardWorkActivityResultReference(
            context_id=context_id,
            result_id=result.result_id,
            title=result.title,
            version=result.version,
        )
        return DashboardWorkActivityResultSubmission(
            context_id=context_id,
            message_id=message.meta.id,
            source_seq=position,
            recorded_at=message.meta.at,
            title=result.title,
            version=result.version,
            work_item_id=result.work_item_id,
            source_context_id=result.source_context_id,
            source_run_id=result.source_run_id,
            associations=_associations(
                context_id,
                work_ids=() if result.work_item_id is None else (result.work_item_id,),
                result=reference,
            ),
            detail=DashboardWorkActivityResultDetail(
                context_id=context_id,
                result_id=result.result_id,
            ),
            result=result,
        )
    if (
        message.meta.name == WORK_COMPLETED
        and isinstance(payload, WorkCompleted)
        and payload.result is not None
    ):
        return await _project_submission(
            positioned, context_id=context_id, facts=facts, high_water=high_water
        )
    if message.meta.name in _WORK_ACTIVITY_PAYLOADS:
        if not isinstance(payload, _WORK_ACTIVITY_PAYLOADS[message.meta.name]):
            raise ValueError("Work activity requires its canonical typed payload")
        return await _project_work_change(
            positioned, context_id=context_id, facts=facts, high_water=high_water
        )
    if message.meta.name == STEP_EXIT_RECORDED:
        return await _project_step_outcome(
            positioned, context_id=context_id, facts=facts, high_water=high_water
        )
    if message.meta.name == CONTEXT_OPENED:
        return _project_creation(
            positioned, context_id=context_id, associations=associations
        )
    if message.meta.name == STEP_STARTED:
        return await _project_step_start(
            positioned, context_id=context_id, facts=facts, high_water=high_water
        )
    if message.meta.name == MESSAGE_POSTED:
        return await _project_interaction(
            positioned, context_id=context_id, facts=facts, associations=associations
        )
    if message.meta.name == EVENT_FIRED:
        return _project_event_fired(
            positioned, context_id=context_id, associations=associations, facts=facts
        )
    if message.meta.name == EVENT_SOURCE_CONDITION_FAILED:
        return _project_event_rejected(
            positioned, context_id=context_id, associations=associations, facts=facts
        )
    return None


async def _project_step_outcome(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    payload = message.data
    if not isinstance(payload, StepExitRecorded):
        raise ValueError("Execution outcome requires its typed exit fact")
    if payload.context_id != context_id:
        return None
    terminal_kind = ObservedStepTerminalKind(payload.terminal.kind.value)
    if terminal_kind is ObservedStepTerminalKind.COMPLETED:
        if not isinstance(payload.transition, RunReturn):
            return None
        title, trigger, produced, result_count = await facts.returned_run(
            payload.run_id, position
        )
        return DashboardWorkActivityGoalReturned(
            context_id=context_id,
            message_id=message.meta.id,
            source_seq=position,
            recorded_at=message.meta.at,
            run_id=payload.run_id,
            run_title=title,
            trigger=trigger,
            produced=produced,
            result_count=result_count,
            step_id=payload.step_id,
            step_seq=facts.step_seq(payload.step_id),
            associations=_associations(context_id, work_ids=()),
            detail=DashboardWorkActivityStepDetail(
                context_id=context_id, run_id=payload.run_id, step_id=payload.step_id
            ),
        )
    if payload.execution is not None:
        runtime = payload.execution.runtime_context.decode()
        if (runtime.context_id, runtime.run_id, runtime.step_id) != (
            context_id,
            payload.run_id,
            payload.step_id,
        ):
            raise ValueError("Execution outcome must retain its exact runtime origin")
    transition_ids = await facts.work_item_ids(
        context_id, payload.run_id, payload.step_id, high_water
    )
    work_ids = tuple(dict.fromkeys(transition_ids or ()))
    return DashboardWorkActivityStepOutcome(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        run_id=payload.run_id,
        step_id=payload.step_id,
        step_seq=facts.step_seq(payload.step_id),
        intent_summary=None
        if payload.execution is None
        else payload.execution.intent_summary,
        work_item_ids=work_ids,
        terminal=DashboardWorkActivityTerminal(
            message_id=message.meta.id,
            source_seq=position,
            recorded_at=message.meta.at,
            kind=terminal_kind,
            error=dashboard_step_error(payload.terminal.error),
            interrupted=True if payload.terminal.interrupted_before_code else None,
        ),
        associations=_associations(
            context_id,
            work_ids=work_ids
            if payload.execution is not None or transition_ids is not None
            else None,
            complete_plans=payload.execution is not None and transition_ids is not None,
        ),
        detail=DashboardWorkActivityStepDetail(
            context_id=context_id, run_id=payload.run_id, step_id=payload.step_id
        ),
    )


def _project_creation(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    associations: DashboardWorkActivityAssociations,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    payload = message.data
    if not isinstance(payload, ContextOpened):
        raise ValueError("Context creation requires its typed payload")
    if payload.context_id != context_id:
        return None
    return DashboardWorkActivityCreation(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        associations=associations,
        detail=DashboardWorkActivityRawMessageDetail(
            context_id=context_id, message_id=message.meta.id
        ),
    )


async def _project_step_start(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    payload = message.data
    if not isinstance(payload, StepStarted):
        raise ValueError("Step activity requires its typed start payload")
    step = payload.step
    if step.context_id != context_id:
        return None
    if step.started_message_id != message.meta.id or step.started_at != message.meta.at:
        raise ValueError("Step start disagrees with its immutable envelope")
    terminal_view, execution = await _step_terminal(
        step,
        position=position,
        message_id=message.meta.id,
        context_id=context_id,
        facts=facts,
        high_water=high_water,
    )
    transition_ids = await facts.work_item_ids(
        context_id, step.run_id, step.step_id, high_water
    )
    work_ids = tuple(dict.fromkeys(transition_ids or ()))
    return DashboardWorkActivityStep(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        run_id=step.run_id,
        step_id=step.step_id,
        step_seq=int(step.seq),
        run_wake_message_id=facts.run_wake_message_id(step.run_id),
        intent_summary=None if execution is None else execution.intent_summary,
        work_item_ids=work_ids,
        terminal=terminal_view,
        associations=_associations(
            context_id,
            work_ids=None if execution is None and transition_ids is None else work_ids,
            complete_plans=execution is not None and transition_ids is not None,
        ),
        detail=DashboardWorkActivityStepDetail(
            context_id=context_id, run_id=step.run_id, step_id=step.step_id
        ),
    )


async def _step_terminal(
    step: StepProjection,
    *,
    position: LogPosition,
    message_id: MessageId,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> tuple[DashboardWorkActivityTerminal | None, StepExecutionRecord | None]:
    terminal_id = derive_step_terminal_message_id(message_id)
    terminal_fact = await _read(facts, context_id, terminal_id, high_water=high_water)
    terminal_view = None
    execution = None
    if terminal_fact is not None and terminal_fact[0] <= high_water:
        terminal_position, _, terminal_message = terminal_fact
        terminal_payload = terminal_message.data
        if terminal_message.meta.name != STEP_EXIT_RECORDED or not isinstance(
            terminal_payload, StepExitRecorded
        ):
            raise ValueError("Step terminal identity requires its typed exit fact")
        if (
            terminal_payload.context_id,
            terminal_payload.run_id,
            terminal_payload.step_id,
            terminal_payload.attempt,
        ) != (
            context_id,
            step.run_id,
            step.step_id,
            step.attempt,
        ) or terminal_position <= position:
            raise ValueError("Step terminal belongs to another execution tuple")
        StepProjection.model_validate(
            {
                **step.model_dump(mode="python"),
                "execution": terminal_payload.execution,
                "terminal": terminal_payload.terminal,
                "terminal_message_id": terminal_id,
                "terminal_at": terminal_message.meta.at,
            }
        )
        terminal_view = DashboardWorkActivityTerminal(
            message_id=terminal_id,
            source_seq=terminal_position,
            recorded_at=terminal_message.meta.at,
            kind=ObservedStepTerminalKind(terminal_payload.terminal.kind.value),
            error=dashboard_step_error(terminal_payload.terminal.error),
            waiting_for_approval=(
                True
                if isinstance(terminal_payload.transition, RunWait)
                and terminal_payload.transition.reason is not None
                and terminal_payload.transition.reason.kind
                is RunWaitReasonKind.APPROVAL_PENDING
                else None
            ),
            interrupted=(
                True if terminal_payload.terminal.interrupted_before_code else None
            ),
        )
        execution = terminal_payload.execution
    return terminal_view, execution


def _recorded_result(
    payload: WorkCompleted,
    context_id: ContextId,
    message_id: MessageId,
    committed_at: OccurredAt,
    facts: ActivityFactReads,
) -> DashboardContextResultView:
    """The version this completion committed, using media types already on the snapshot."""

    media_types: dict[ResourceId, str | None] = {}
    if payload.result is not None:
        for attachment in payload.result.resources:
            media_types[attachment.resource_id] = facts.resource_media_type(
                attachment.resource_id
            )
    return recorded_result_view(
        context_id=context_id,
        message_id=message_id,
        committed_at=committed_at,
        payload=payload,
        media_types=media_types,
    )


def _current_handling(
    facts: ActivityFactReads, message_id: MessageId, run_id: RunId | None
) -> InteractionRequestLifecycleState | None:
    """Current request handling, or unavailable when this read cannot compute it."""

    return facts.request_handling(message_id, run_id)


async def _project_submission(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    payload = message.data
    if not isinstance(payload, WorkCompleted) or payload.result is None:
        raise ValueError("Result activity requires a completion with files")
    version = payload.result.version
    reference = DashboardWorkActivityResultReference(
        context_id=context_id,
        result_id=message.meta.id,
        title=payload.result.title,
        version=version,
    )
    return DashboardWorkActivityResultSubmission(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        title=payload.result.title,
        version=version,
        work_item_id=payload.work_item_id,
        source_context_id=context_id if payload.run_id is not None else None,
        source_run_id=payload.run_id,
        associations=_associations(
            context_id, work_ids=(payload.work_item_id,), result=reference
        ),
        detail=DashboardWorkActivityResultDetail(
            context_id=context_id, result_id=message.meta.id
        ),
        result=_recorded_result(
            payload, context_id, message.meta.id, message.meta.at, facts
        ),
    )


async def _project_interaction(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
    associations: DashboardWorkActivityAssociations,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    payload = message.data
    if not isinstance(payload, MessagePosted):
        raise ValueError("Interaction activity requires its typed Message payload")
    content = payload.content
    detail = DashboardWorkActivityMessageDetail(
        context_id=context_id,
        channel_id=payload.channel_id,
        message_id=message.meta.id,
    )
    if isinstance(content, InteractionRequestContent):
        if content.context_id != context_id:
            return None
        return DashboardWorkActivityInteractionRequest(
            context_id=context_id,
            message_id=message.meta.id,
            source_seq=position,
            recorded_at=message.meta.at,
            associations=associations,
            channel_id=payload.channel_id,
            request_kind=content.request.intent,
            title=content.request.title,
            permissions=_request_permissions(content.request),
            current_handling=_current_handling(facts, message.meta.id, content.run_id),
            detail=detail,
        )
    if not isinstance(content, InteractionResponseContent):
        return None
    request_id = message.meta.reply_to
    if request_id is None:
        raise ValueError("Interaction response requires its exact request identity")
    parent = await _read(facts, context_id, request_id)
    if parent is None or parent[0] >= position:
        raise ValueError("Interaction response requires an earlier immutable request")
    request_message = parent[2]
    request_payload = request_message.data
    if (
        request_message.meta.name != MESSAGE_POSTED
        or not isinstance(request_payload, MessagePosted)
        or not isinstance(request_payload.content, InteractionRequestContent)
    ):
        raise ValueError("Interaction response parent must be a typed request")
    request_content = request_payload.content
    if request_content.context_id != context_id:
        return None
    if (
        request_payload.channel_id != payload.channel_id
        or request_content.request.intent != content.response.intent
    ):
        raise ValueError(
            "Interaction response must match its request Channel and intent"
        )
    return DashboardWorkActivityInteractionResponse(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        associations=associations,
        channel_id=payload.channel_id,
        request_message_id=request_id,
        request_title=request_content.request.title,
        request_permissions=_request_permissions(request_content.request),
        summary=_response_summary(content.response, request_content.request),
        detail=detail,
        answered_by_policy=content.answered_by_policy,
    )


def _project_event_fired(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    associations: DashboardWorkActivityAssociations,
    facts: ActivityFactReads,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    payload = message.data
    if not isinstance(payload, EventFired):
        raise ValueError("Event firing requires its typed immutable payload")
    return DashboardWorkActivityEventFired(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        associations=associations,
        event_id=payload.subscription_id,
        source_kind=payload.source.kind,
        source=_event_source_of(facts, payload.subscription_id),
        action_kind=payload.action.kind,
        detail=DashboardWorkActivityEventDetail(
            context_id=context_id,
            event_id=payload.subscription_id,
            activity_id=message.meta.id,
        ),
    )


def _project_event_rejected(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    associations: DashboardWorkActivityAssociations,
    facts: ActivityFactReads,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    payload = message.data
    if not isinstance(payload, EventSourceConditionFailed):
        raise ValueError("Event rejection requires its typed immutable payload")
    return DashboardWorkActivityEventSourceRejected(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        associations=associations,
        event_id=payload.subscription_id,
        source_kind=payload.source.kind,
        source=_event_source_of(facts, payload.subscription_id),
        detail=DashboardWorkActivityEventDetail(
            context_id=context_id,
            event_id=payload.subscription_id,
            activity_id=message.meta.id,
        ),
    )


async def _read(
    facts: ActivityFactReads,
    context_id: ContextId,
    message_id: MessageId,
    *,
    high_water: LogPosition | None = None,
) -> PositionedMessage | None:
    positioned = await facts.message(context_id, message_id)
    if positioned is not None:
        position, schema_version, message = positioned
        if high_water is not None and position > high_water:
            return None
        if (
            position < 1
            or type(schema_version) is not int
            or schema_version < 1
            or message.meta.id != message_id
        ):
            raise ValueError(
                "Exact activity association has invalid identity or schema"
            )
    return positioned


async def _project_work_change(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> DashboardWorkActivityWorkChange:
    position, _, message = positioned
    payload = message.data
    anchor = admission_wait_anchor(message.meta.id)
    execution = None
    goal = None
    prerequisite_goal = None
    wait = None
    cancellation_outcome = None
    note = None
    match payload:
        case WorkCreated(work_item=definition):
            if definition.context_id != context_id:
                raise ValueError("Work creation belongs to another Context")
            work_ids = (definition.work_item_id,)
            goal = definition.goal
            if (
                definition.created_by_run_id is not None
                and definition.created_from_step_id is not None
            ):
                execution = DashboardWorkActivityStepDetail(
                    context_id=context_id,
                    run_id=definition.created_by_run_id,
                    step_id=definition.created_from_step_id,
                )
        case (
            WorkStarted()
            | WorkUpdated()
            | WorkCompleted()
            | WorkCancelled()
            | WorkWaitRegistered()
            | WorkWaitResolved()
            | WorkWaitWithdrawn()
            | WorkWaitDeadlineNoticed()
            | WorkWaitConditionFailed()
        ):
            work_ids = (payload.work_item_id,)
        case _:
            raise ValueError("Unsupported Work activity payload")
    if isinstance(payload, WorkExecutionTrace) and payload.run_id is not None:
        if payload.step_id is None:
            raise ValueError("Work execution provenance requires its exact Step")
        execution = DashboardWorkActivityStepDetail(
            context_id=context_id, run_id=payload.run_id, step_id=payload.step_id
        )
    if isinstance(payload, WorkUpdated):
        goal = payload.goal
    if goal is None:
        goal = facts.work_goal(work_ids[0])
    if isinstance(payload, WorkWaitRegistered):
        wait = await _wait_view(
            payload.wait,
            registered_at=message.meta.at,
            context_id=context_id,
            facts=facts,
            high_water=high_water,
        )
    elif isinstance(
        payload,
        (
            WorkWaitResolved
            | WorkWaitWithdrawn
            | WorkWaitDeadlineNoticed
            | WorkWaitConditionFailed
        ),
    ):
        wait = await _registered_wait_view(
            payload.registration_id,
            context_id=context_id,
            facts=facts,
            high_water=high_water,
        )
    if isinstance(payload, WorkCancelled):
        cancellation_outcome = payload.result
        note = payload.note
    if (
        isinstance(payload, WorkWaitConditionFailed)
        and payload.owner_context_id != context_id
    ):
        raise ValueError("Work condition failure belongs to another Context")
    return DashboardWorkActivityWorkChange(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        message_name=message.meta.name,
        work_item_ids=work_ids,
        goal=goal,
        prerequisite_goal=prerequisite_goal,
        wait=wait,
        resolution_message_ids=(
            payload.resolution_ids if isinstance(payload, WorkWaitResolved) else None
        ),
        cancellation_outcome=cancellation_outcome,
        note=note,
        execution=execution,
        associations=_associations(context_id, work_ids=work_ids),
        detail=DashboardWorkActivityRawMessageDetail(
            context_id=context_id,
            message_id=message.meta.id if anchor is None else anchor[0],
        ),
    )


async def _registered_wait_view(
    registration_id: MessageId,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> DashboardWorkActivityWait | None:
    registered = await _read(facts, context_id, registration_id, high_water=high_water)
    if registered is None or registered[2].meta.name != WORK_WAIT_REGISTERED:
        return None
    payload = registered[2].data
    if not isinstance(payload, WorkWaitRegistered):
        raise ValueError("Work wait registration requires its typed payload")
    return await _wait_view(
        payload.wait,
        registered_at=registered[2].meta.at,
        context_id=context_id,
        facts=facts,
        high_water=high_water,
    )


async def _wait_view(
    wait: WorkWait,
    *,
    registered_at: OccurredAt,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> DashboardWorkActivityWait:
    subjects: tuple[DashboardWorkActivityWaitSubject, ...]
    match wait:
        case DeadlineWorkWait():
            return DashboardWorkActivityWait(
                subjects=(DashboardWorkActivityWaitTime(at=wait.due_at),),
                registered_at=registered_at,
            )
        case OperationWorkWait():
            names = [
                await facts.operation_tool_name(identity)
                for identity in wait.operation_ids
            ]
            subjects = (
                DashboardWorkActivityWaitOperation(
                    tool_names=tuple(
                        dict.fromkeys(name for name in names if name is not None)
                    ),
                    count=len(wait.operation_ids),
                ),
            )
        case MessageWorkWait():
            subjects = tuple(
                [
                    await _match_subject(
                        match,
                        context_id=context_id,
                        facts=facts,
                        high_water=high_water,
                    )
                    for match in wait.matches
                ]
            )
    return DashboardWorkActivityWait(
        subjects=subjects,
        registered_at=registered_at,
        deadline_at=wait.deadline_at,
    )


async def _match_subject(
    match: MessageMatch,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> DashboardWorkActivityWaitSubject:
    if match.reply_to is not None:
        parent = await _read(facts, context_id, match.reply_to, high_water=high_water)
        payload = None if parent is None else parent[2].data
        if isinstance(payload, MessagePosted) and isinstance(
            payload.content, InteractionRequestContent
        ):
            request = payload.content.request
            return DashboardWorkActivityWaitAnswer(
                request_kind=request.intent,
                request_message_id=match.reply_to,
                title=request.title,
                permissions=_request_permissions(request),
            )
        return DashboardWorkActivityWaitReply()
    subscription = awaited_subscription_id(match)
    if subscription is not None:
        identity = SubscriptionId(subscription)
        source = facts.event_source(identity)
        return DashboardWorkActivityWaitEvent(
            event_id=identity,
            source_kind=None if source is None else source[0],
            source=None if source is None else source[1],
        )
    if match.awaited_identity is not None:
        return DashboardWorkActivityWaitHandle(
            handle_kind=match.awaited_identity.kind,
            label=_handle_label(match.awaited_identity),
        )
    return DashboardWorkActivityWaitMessage()


def _handle_label(identity: HandlePublicIdentity) -> str | None:
    match identity:
        case ShellInvocationIdentity():
            return " ".join(identity.command)
        case McpCallIdentity():
            return f"{identity.server_name}.{identity.tool_name}"
        case WebDownloadIdentity() | WebRequestIdentity():
            return identity.url
        case WebSearchIdentity():
            return identity.query
        case RuntimeInstallIdentity():
            return ", ".join(identity.requirements)
        case RuntimePackageIdentity():
            return identity.spec
        case CodeHandleIdentity() | EmailConnectIdentity() | IMSetupIdentity():
            return identity.name
        case _:
            return None


def _event_source_of(
    facts: ActivityFactReads, event_id: SubscriptionId
) -> TimerEventSource | FileEventSource | None:
    source = facts.event_source(event_id)
    return None if source is None else source[1]


def _request_permissions(request: InteractionRequest) -> tuple[PermissionRequest, ...]:
    return request.permissions if isinstance(request, ApprovalRequest) else ()


def _associations(
    context_id: ContextId,
    *,
    work_ids: tuple[WorkItemId, ...] | None = None,
    result: DashboardWorkActivityResultReference | None = None,
    complete_plans: bool = True,
) -> DashboardWorkActivityAssociations:
    return DashboardWorkActivityAssociations(
        plans=DashboardWorkActivityPlanAssociations(
            availability=DashboardWorkActivityAssociationAvailability.UNAVAILABLE
            if work_ids is None or not complete_plans
            else DashboardWorkActivityAssociationAvailability.AVAILABLE,
            references=()
            if work_ids is None
            else tuple(
                DashboardWorkActivityPlanReference(
                    context_id=context_id, work_item_id=identity, title=None
                )
                for identity in work_ids
            ),
        ),
        results=DashboardWorkActivityResultAssociations(
            availability=DashboardWorkActivityAssociationAvailability.UNAVAILABLE
            if result is None
            else DashboardWorkActivityAssociationAvailability.AVAILABLE,
            references=() if result is None else (result,),
        ),
    )


def _option_label(request: InteractionRequest, value: str) -> str:
    """The label the Agent gave an option; the value itself when no option carries it."""

    options = (
        request.options
        if isinstance(request, ChooseOneRequest | ChooseManyRequest)
        else ()
    )
    return next((option.label for option in options if option.value == value), value)


def _response_summary(
    response: InteractionResponse, request: InteractionRequest
) -> DashboardWorkActivityResponseSummary:
    match response:
        case ApprovalResponse():
            return DashboardWorkActivityApprovalSummary(decision=response.decision)
        case ConfirmationResponse():
            return DashboardWorkActivityConfirmationSummary(
                confirmed=response.confirmed
            )
        case CollectInputResponse():
            return DashboardWorkActivityInputSummary(rejected=response.rejected)
        case CollectSecretResponse():
            return DashboardWorkActivitySecretSummary(rejected=response.rejected)
        case ChooseOneResponse():
            return DashboardWorkActivityChooseOneSummary(
                selected_label=None
                if response.selected_value is None
                else _option_label(request, response.selected_value),
                custom_text=response.custom_text,
            )
        case ChooseManyResponse():
            return DashboardWorkActivityChooseManySummary(
                selected_labels=tuple(
                    _option_label(request, value) for value in response.selected_values
                ),
                custom_text=response.custom_text,
            )
    raise TypeError("Unsupported interaction response variant")
