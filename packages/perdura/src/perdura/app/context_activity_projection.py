"""Project one immutable activity fact and its exact bounded associations."""

from typing import Protocol

from perdura.abi.execution.run_wait_reason import RunWaitReasonKind
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import InteractionRequestLifecycleView
from perdura.abi.plugin.events import (
    EventExecutionKind,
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
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_views import code_run_error
from perdura.app.context_result_queries import (
    published_result_view,
    recorded_result_view,
)
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityApprovalSummary,
    DashboardWorkActivityAssociationAvailability,
    DashboardWorkActivityAssociations,
    DashboardWorkActivityChooseManySummary,
    DashboardWorkActivityChooseOneSummary,
    DashboardWorkActivityCodeRun,
    DashboardWorkActivityCodeRunDetail,
    DashboardWorkActivityCodeRunOutcome,
    DashboardWorkActivityConfirmationSummary,
    DashboardWorkActivityCreation,
    DashboardWorkActivityEventDetail,
    DashboardWorkActivityEventFired,
    DashboardWorkActivityEventSourceRejected,
    DashboardWorkActivityInferenceDetail,
    DashboardWorkActivityInferenceReturned,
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
    DashboardWorkActivityTerminal,
    DashboardWorkActivityTrigger,
    DashboardWorkActivityWorkChange,
)
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunStatus,
)
from perdura.contracts.dashboard.contexts import DashboardContextResultView
from perdura.contracts.messaging.channels import UnreadableRecord
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_definitions import (
    CODE_RUN_SUBMITTED,
    INFERENCE_ENDED,
    CodeRunSubmitted,
    InferenceEnded,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunSettled,
    inference_public_id,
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
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_MESSAGE_PAYLOADS,
)
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkExecutionTrace,
    WorkStarted,
    WorkUpdated,
)
from perdura.kernel.context.work.publications import (
    RESULT_VERSION_PUBLISHED,
    PublishedResult,
)
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.run.commands import RunReturn, RunWait
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    StepExitRecorded,
    StepStarted,
)
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    WorkItemId,
)

_UNSUCCESSFUL = frozenset(
    {
        DashboardCodeRunStatus.FAILED,
        DashboardCodeRunStatus.CANCELLED,
        DashboardCodeRunStatus.INTERRUPTED,
        DashboardCodeRunStatus.UNREADABLE,
    }
)

_WORK_ACTIVITY_PAYLOADS = dict(WORK_MESSAGE_PAYLOADS)


def activity_work_message_names() -> tuple[MessageName, ...]:
    return tuple(_WORK_ACTIVITY_PAYLOADS)


class ActivityFactReads(Protocol):
    async def message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...

    async def posted_message(
        self, message_id: MessageId
    ) -> PostedCommunicationMessage | None: ...

    async def code_run(self, code_run_id: str) -> CodeRunFact | None: ...

    async def work_item_ids(
        self, fact: CodeRunFact, high_water: LogPosition
    ) -> tuple[WorkItemId, ...]: ...

    async def work_change_source(
        self, work_item_id: WorkItemId, name: MessageName, recorded_at: OccurredAt
    ) -> CodeRunFact | None: ...

    async def work_goal(self, work_item_id: WorkItemId) -> str | None: ...

    async def requested_task(self, refs: tuple[MessageId, ...]) -> str | None: ...

    async def returned_inference(
        self, run_id: InferenceAddress, position: LogPosition
    ) -> tuple[str, DashboardWorkActivityTrigger, bool, int] | None:
        """None when the row of that Inference does not read."""
        ...

    async def waits_for_code(
        self, inference_id: OperationId, recorded_at: OccurredAt
    ) -> bool: ...

    async def inference_wake_message_id(
        self, run_id: InferenceAddress
    ) -> MessageId | None: ...

    async def event_source_kind(
        self, message_id: MessageId, event_id: SubscriptionId
    ) -> EventSourceKind | None: ...

    async def event_source(
        self, event_id: SubscriptionId
    ) -> TimerEventSource | FileEventSource | None: ...

    async def resource_media_type(self, resource_id: ResourceId) -> str | None: ...

    async def request_handling(
        self, message_id: MessageId, content: InteractionRequestContent
    ) -> InteractionRequestLifecycleView | None: ...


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
            await facts.resource_media_type(payload.file.resource.resource_id),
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
            source_inference_id=result.source_inference_id,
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
    if message.meta.name in {STEP_EXIT_RECORDED, CODE_RUN_SETTLED}:
        return await _project_settled(
            positioned, context_id=context_id, facts=facts, high_water=high_water
        )
    if message.meta.name == INFERENCE_ENDED:
        return await _project_inference_ended(
            positioned, context_id=context_id, facts=facts
        )
    if message.meta.name == CONTEXT_OPENED:
        return _project_creation(
            positioned, context_id=context_id, associations=associations
        )
    if message.meta.name in {STEP_STARTED, CODE_RUN_SUBMITTED}:
        return await _project_code_run(
            positioned, context_id=context_id, facts=facts, high_water=high_water
        )
    if message.meta.name == MESSAGE_POSTED:
        return await _project_interaction(
            positioned, context_id=context_id, facts=facts, associations=associations
        )
    if message.meta.name == EVENT_FIRED:
        return await _project_event_fired(
            positioned, context_id=context_id, associations=associations, facts=facts
        )
    if message.meta.name == EVENT_SOURCE_CONDITION_FAILED:
        return await _project_event_rejected(
            positioned, context_id=context_id, associations=associations, facts=facts
        )
    return None


async def _project_settled(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    payload = message.data
    if isinstance(payload, StepExitRecorded):
        if payload.context_id != context_id:
            return None
        identity = str(payload.step_id)
        if isinstance(payload.transition, RunReturn) and payload.terminal.error is None:
            return await _returned(
                positioned, context_id, InferenceAddress(str(payload.run_id)), facts
            )
    elif isinstance(payload, CodeRunSettled):
        identity = str(payload.code_run_id)
    else:
        raise ValueError("Execution outcome requires its typed settlement fact")
    fact = await facts.code_run(identity)
    if fact is None or fact.status not in _UNSUCCESSFUL:
        return None
    work_ids = await facts.work_item_ids(fact, high_water)
    return DashboardWorkActivityCodeRunOutcome(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        inference_id=fact.inference_id,
        code_run_id=fact.code_run_id,
        number=fact.number,
        origin=fact.origin,
        title=fact.title,
        work_item_ids=work_ids,
        terminal=_terminal(positioned, fact),
        associations=_associations(context_id, work_ids=work_ids),
        detail=_code_run_detail(fact),
    )


async def _project_inference_ended(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
) -> DashboardWorkActivityItem | None:
    message = positioned[2]
    payload = message.data
    if not isinstance(payload, InferenceEnded):
        raise ValueError("An ended Inference requires its typed fact")
    origin = payload.inference_origin
    # An Inference that left code running is not done: the one its CodeRun
    # wakes carries the answer.
    if origin is None or await facts.waits_for_code(
        origin.operation_id, message.meta.at
    ):
        return None
    return await _returned(positioned, context_id, inference_public_id(origin), facts)


async def _returned(
    positioned: PositionedMessage,
    context_id: ContextId,
    run_id: InferenceAddress,
    facts: ActivityFactReads,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    returned = await facts.returned_inference(run_id, position)
    if returned is None:
        return None
    title, trigger, produced, result_count = returned
    return DashboardWorkActivityInferenceReturned(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        inference_id=run_id,
        inference_title=title,
        trigger=trigger,
        produced=produced,
        result_count=result_count,
        associations=_associations(context_id, work_ids=()),
        detail=DashboardWorkActivityInferenceDetail(
            context_id=context_id, inference_id=run_id
        ),
    )


def _terminal(
    positioned: PositionedMessage, fact: CodeRunFact
) -> DashboardWorkActivityTerminal:
    position, _, message = positioned
    return DashboardWorkActivityTerminal(
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        status=fact.status,
        error=code_run_error(fact),
        unreadable=None
        if fact.unreadable is None
        else UnreadableRecord(kind=fact.unreadable.kind, key=fact.unreadable.key),
        # A Step's exit, archived CodeRun or not, says it waited for approval.
        waiting_for_approval=True if _waited_for_approval(message) else None,
    )


def _waited_for_approval(exited: Message) -> bool:
    """Whether a Step a released build recorded ended waiting for an approval."""

    payload = exited.data
    return (
        isinstance(payload, StepExitRecorded)
        and isinstance(payload.transition, RunWait)
        and payload.transition.reason is not None
        and payload.transition.reason.kind is RunWaitReasonKind.APPROVAL_PENDING
    )


def _code_run_detail(fact: CodeRunFact) -> DashboardWorkActivityCodeRunDetail:
    return DashboardWorkActivityCodeRunDetail(
        context_id=fact.context_id,
        inference_id=fact.inference_id,
        code_run_id=fact.code_run_id,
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


async def _project_code_run(
    positioned: PositionedMessage,
    *,
    context_id: ContextId,
    facts: ActivityFactReads,
    high_water: LogPosition,
) -> DashboardWorkActivityItem | None:
    position, _, message = positioned
    payload = message.data
    if isinstance(payload, StepStarted):
        if payload.step.context_id != context_id:
            return None
        identity = str(payload.step.step_id)
    elif isinstance(payload, CodeRunSubmitted):
        identity = str(payload.code_run_id)
    else:
        raise ValueError("CodeRun activity requires its typed submission")
    fact = await facts.code_run(identity)
    if fact is None:
        raise ValueError("A recorded CodeRun is absent from its Context")
    settled = None
    if fact.settled_message_id is not None:
        settled = await _read(
            facts, context_id, fact.settled_message_id, high_water=high_water
        )
    work_ids = await facts.work_item_ids(fact, high_water)
    return DashboardWorkActivityCodeRun(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        inference_id=fact.inference_id,
        code_run_id=fact.code_run_id,
        number=fact.number,
        origin=fact.origin,
        inference_wake_message_id=None
        if fact.inference_id is None
        else await facts.inference_wake_message_id(fact.inference_id),
        title=fact.title,
        work_item_ids=work_ids,
        terminal=None if settled is None else _terminal(settled, fact),
        associations=_associations(context_id, work_ids=work_ids),
        detail=_code_run_detail(fact),
    )


async def _recorded_result(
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
            media_types[attachment.resource_id] = await facts.resource_media_type(
                attachment.resource_id
            )
    return recorded_result_view(
        context_id=context_id,
        message_id=message_id,
        committed_at=committed_at,
        payload=payload,
        media_types=media_types,
    )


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
        source_inference_id=None
        if payload.run_id is None
        else InferenceAddress(str(payload.run_id)),
        associations=_associations(
            context_id, work_ids=(payload.work_item_id,), result=reference
        ),
        detail=DashboardWorkActivityResultDetail(
            context_id=context_id, result_id=message.meta.id
        ),
        result=await _recorded_result(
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
    posted = await facts.posted_message(message.meta.id)
    if posted is None:
        raise ValueError("Interaction activity requires its stored Message")
    content = posted.content
    detail = DashboardWorkActivityMessageDetail(
        context_id=context_id,
        channel_id=posted.channel_id,
        message_id=message.meta.id,
    )
    if isinstance(content, InteractionRequestContent):
        if content.context_id != context_id:
            return None
        handling = await facts.request_handling(message.meta.id, content)
        error = None if handling is None else handling.error
        return DashboardWorkActivityInteractionRequest(
            context_id=context_id,
            message_id=message.meta.id,
            source_seq=position,
            recorded_at=message.meta.at,
            associations=associations,
            channel_id=posted.channel_id,
            request_kind=content.request.intent,
            title=content.request.title,
            permissions=_request_permissions(content.request),
            current_handling=None if handling is None else handling.state,
            possibly_delivered=error is not None and error.possibly_delivered,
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
    request = await facts.posted_message(request_id)
    if request is None or not isinstance(request.content, InteractionRequestContent):
        raise ValueError("Interaction response parent must be a typed request")
    request_content = request.content
    if request_content.context_id != context_id:
        return None
    if (
        request.channel_id != posted.channel_id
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
        channel_id=posted.channel_id,
        request_message_id=request_id,
        request_title=request_content.request.title,
        request_permissions=_request_permissions(request_content.request),
        summary=_response_summary(content.response, request_content.request),
        detail=detail,
        answered_by_policy=content.answered_by_policy,
    )


async def _project_event_fired(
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
        source_kind=await facts.event_source_kind(
            message.meta.id, payload.subscription_id
        ),
        source=await facts.event_source(payload.subscription_id),
        action_kind=EventExecutionKind.CODE
        if payload.runs_code
        else EventExecutionKind.WAKE,
        detail=DashboardWorkActivityEventDetail(
            context_id=context_id,
            event_id=payload.subscription_id,
            activity_id=message.meta.id,
        ),
    )


async def _project_event_rejected(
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
        source_kind=await facts.event_source_kind(
            message.meta.id, payload.subscription_id
        ),
        source=await facts.event_source(payload.subscription_id),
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
    step_id = None
    goal = None
    prerequisite_goal = None
    cancellation_outcome = None
    note = None
    match payload:
        case WorkCreated(work_item=definition):
            if definition.context_id != context_id:
                raise ValueError("Work creation belongs to another Context")
            work_ids = (definition.work_item_id,)
            goal = definition.goal
            if goal is None:
                # The goal it was asked with; its owner may have changed it since.
                goal = await facts.requested_task(payload.initial_refs)
            step_id = definition.created_from_step_id
        case WorkStarted() | WorkUpdated() | WorkCompleted() | WorkCancelled():
            work_ids = (payload.work_item_id,)
        case _:
            raise ValueError("Unsupported Work activity payload")
    if isinstance(payload, WorkExecutionTrace):
        step_id = payload.step_id
    source = (
        await facts.work_change_source(work_ids[0], message.meta.name, message.meta.at)
        if step_id is None
        else await facts.code_run(str(step_id))
    )
    if isinstance(payload, WorkUpdated):
        goal = payload.goal
    if goal is None:
        goal = await facts.work_goal(work_ids[0])
    if isinstance(payload, WorkCancelled):
        cancellation_outcome = payload.result
        note = payload.note
    return DashboardWorkActivityWorkChange(
        context_id=context_id,
        message_id=message.meta.id,
        source_seq=position,
        recorded_at=message.meta.at,
        message_name=message.meta.name,
        work_item_ids=work_ids,
        goal=goal,
        prerequisite_goal=prerequisite_goal,
        cancellation_outcome=cancellation_outcome,
        note=note,
        execution=None if source is None else _code_run_detail(source),
        associations=_associations(context_id, work_ids=work_ids),
        detail=DashboardWorkActivityRawMessageDetail(
            context_id=context_id,
            message_id=message.meta.id,
        ),
    )


def _request_permissions(request: InteractionRequest) -> tuple[PermissionRequest, ...]:
    return request.permissions if isinstance(request, ApprovalRequest) else ()


def _associations(
    context_id: ContextId,
    *,
    work_ids: tuple[WorkItemId, ...] | None = None,
    result: DashboardWorkActivityResultReference | None = None,
) -> DashboardWorkActivityAssociations:
    return DashboardWorkActivityAssociations(
        plans=DashboardWorkActivityPlanAssociations(
            availability=DashboardWorkActivityAssociationAvailability.UNAVAILABLE
            if work_ids is None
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
