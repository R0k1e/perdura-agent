"""Activity summaries read exact immutable facts without current-state replay."""

from __future__ import annotations

import pytest
from helpers.runtime_context import runtime_context
from perdura.abi.execution.done_when import ConditionRejection
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.observability import ObservedStepTerminalKind
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.events import (
    EventSourceKind,
    FileEventSource,
    FireOrdinal,
    MsgActionSpec,
    ScheduleId,
    SubscriptionId,
    TimerEventSource,
    TimerEventValue,
)
from perdura.abi.plugin.interaction_protocol import (
    ChoiceOption,
    ChooseManyRequest,
    ChooseManyResponse,
    ChooseOneRequest,
    ChooseOneResponse,
    CollectInputRequest,
    CollectInputResponse,
    CollectSecretRequest,
    CollectSecretResponse,
    InputAnswer,
    InputField,
    InteractionIntent,
    SecretField,
    SecretReferenceAnswer,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.resource_attachment import SubmittedResource
from perdura.app.context_activity_projection import (
    project_activity_fact,
)
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityAssociationAvailability,
    DashboardWorkActivityChooseManySummary,
    DashboardWorkActivityChooseOneSummary,
    DashboardWorkActivityCreation,
    DashboardWorkActivityEventFired,
    DashboardWorkActivityEventSourceRejected,
    DashboardWorkActivityInputSummary,
    DashboardWorkActivityInteractionRequest,
    DashboardWorkActivityInteractionResponse,
    DashboardWorkActivityResultSubmission,
    DashboardWorkActivitySecretSummary,
    DashboardWorkActivityStep,
    DashboardWorkActivityStepOutcome,
    DashboardWorkActivityWaitAnswer,
    DashboardWorkActivityWaitEvent,
    DashboardWorkActivityWorkChange,
)
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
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
from perdura.kernel.context.work.messages import WORK_COMPLETED
from perdura.kernel.context.work.models import (
    WorkCompleted,
    WorkResultVersion,
    WorkWaitRegistered,
    WorkWaitResolved,
)
from perdura.kernel.context.work.wait import (
    MessageMatch,
    MessageWorkWait,
    subscription_handle_match,
)
from perdura.kernel.execution.execution_identity import derive_step_terminal_message_id
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    CancellationMode,
    CancellationReason,
    StepExecutionRecord,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import BaseModel

CONTEXT = ContextId("work")
CHANNEL = ChannelId("channel")


def fact(
    name: MessageName, payload: BaseModel, *, identity: str = "fact", seq: int = 1
) -> PositionedMessage:
    return (
        LogPosition(seq),
        SchemaVersion(1),
        Message(
            meta=MessageMeta(
                id=MessageId(identity),
                name=name,
                at=OccurredAt(seq),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
            ),
            data=payload,
        ),
    )


class ExactFacts:
    def __init__(
        self,
        *facts: PositionedMessage,
        work_ids: tuple[WorkItemId, ...] | None = None,
        goals: dict[WorkItemId, str] | None = None,
        sources: dict[SubscriptionId, FileEventSource] | None = None,
    ) -> None:
        self.facts = {fact[2].meta.id: fact for fact in facts}
        self.read_count = 0
        self.work_ids = work_ids
        self.goals = goals or {}
        self.sources = sources or {}

    def work_goal(self, work_item_id: WorkItemId) -> str | None:
        return self.goals.get(work_item_id)

    def resource_media_type(self, resource_id: ResourceId) -> str | None:
        return None

    def request_handling(
        self, message_id: MessageId, run_id: RunId
    ) -> InteractionRequestLifecycleState | None:
        return None

    def run_wake_message_id(self, run_id: RunId) -> MessageId | None:
        return None

    def step_seq(self, step_id: StepId) -> int:
        return 3

    def event_source(
        self, event_id: SubscriptionId
    ) -> tuple[EventSourceKind, TimerEventSource | FileEventSource | None] | None:
        source = self.sources.get(event_id)
        return None if source is None else (source.kind, source)

    async def operation_tool_name(self, operation_id: OperationId) -> str | None:
        return None

    async def work_item_ids(
        self,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
        high_water: LogPosition,
    ) -> tuple[WorkItemId, ...] | None:
        return self.work_ids

    async def message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        assert context_id == CONTEXT
        self.read_count += 1
        return self.facts.get(message_id)


def result(seq: int, identity: str, replaces: str | None = None) -> PositionedMessage:
    return (
        LogPosition(seq),
        SchemaVersion(1),
        Message(
            meta=MessageMeta(
                id=MessageId(identity),
                name=WORK_COMPLETED,
                at=OccurredAt(seq),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
            ),
            data=WorkCompleted(
                work_item_id=WorkItemId("result-work"),
                result=WorkResultVersion(
                    version=2
                    if (None if replaces is None else MessageId(replaces)) is not None
                    else 1,
                    goal="Publish a result",
                    done_when=None,
                    title="Brief",
                    resources=(
                        SubmittedResource(
                            resource_id=ResourceId("result-body"), name="result.md"
                        ),
                    ),
                ),
            ),
        ),
    )


def request(
    *, context_id: ContextId = CONTEXT, channel_id: ChannelId = CHANNEL, seq: int = 2
) -> PositionedMessage:
    return (
        LogPosition(seq),
        SchemaVersion(1),
        Message(
            meta=MessageMeta(
                id=MessageId("request"),
                name=MESSAGE_POSTED,
                at=OccurredAt(seq),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
            ),
            data=MessagePosted(
                channel_id=channel_id,
                sender_endpoint_id=context_endpoint_id(str(context_id)),
                attachments=(),
                origin=None,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=context_id,
                    run_id=RunId("run"),
                    request=CollectInputRequest(
                        intent=InteractionIntent.COLLECT_INPUT,
                        title="Input needed",
                        body="Explain",
                        fields=(InputField(key="private", label="Answer"),),
                    ),
                ),
            ),
        ),
    )


def response() -> PositionedMessage:
    return (
        LogPosition(4),
        SchemaVersion(1),
        Message(
            meta=MessageMeta(
                id=MessageId("response"),
                name=MESSAGE_POSTED,
                at=OccurredAt(4),
                reply_to=MessageId("request"),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
            ),
            data=MessagePosted(
                channel_id=ChannelId("channel"),
                sender_endpoint_id=dashboard_endpoint_id(str(CONTEXT)),
                attachments=(),
                origin=None,
                content=InteractionResponseContent(
                    kind=MessageContentKind.INTERACTION_RESPONSE,
                    response=CollectInputResponse(
                        intent=InteractionIntent.COLLECT_INPUT,
                        answers=(
                            InputAnswer(field_key="private", value="sensitive input"),
                        ),
                        comment="sensitive comment",
                    ),
                ),
            ),
        ),
    )


@pytest.mark.anyio
async def test_each_submission_uses_its_immutable_replacement_chain() -> None:
    first, second, third = (
        result(1, "first"),
        result(2, "second", "first"),
        result(3, "third", "second"),
    )
    facts = ExactFacts(first, second, third)
    projected = [
        await project_activity_fact(
            fact, context_id=CONTEXT, high_water=LogPosition(2), facts=facts
        )
        for fact in (first, second, third)
    ]
    assert all(
        isinstance(item, DashboardWorkActivityResultSubmission)
        for item in projected[:2]
    )
    assert [
        (item.message_id, item.version)
        for item in projected
        if isinstance(item, DashboardWorkActivityResultSubmission)
    ] == [(MessageId("first"), 1), (MessageId("second"), 2)]
    recorded = projected[0]
    assert isinstance(recorded, DashboardWorkActivityResultSubmission)
    assert recorded.result is not None
    assert recorded.result.resources[0].name == "result.md"
    assert recorded.result.resources[0].media_type is None
    assert projected[2] is None


@pytest.mark.anyio
@pytest.mark.parametrize("stored_version", [1, 2])
async def test_response_summary_contains_only_the_typed_noncontent_outcome(
    stored_version: int,
) -> None:
    posted_response = response()
    posted_request = request()
    item = await project_activity_fact(
        (posted_response[0], SchemaVersion(stored_version), posted_response[2]),
        context_id=CONTEXT,
        high_water=LogPosition(4),
        facts=ExactFacts(
            (posted_request[0], SchemaVersion(stored_version), posted_request[2])
        ),
    )
    assert isinstance(item, DashboardWorkActivityInteractionResponse)
    assert item.request_message_id == MessageId("request")
    assert item.summary == DashboardWorkActivityInputSummary(rejected=False)
    assert item.request_title == "Input needed"
    assert item.detail.message_id == MessageId("response")
    private = ("sensitive input", "sensitive comment")
    assert not any(value in item.model_dump_json() for value in private)


@pytest.mark.anyio
async def test_foreign_request_cannot_attribute_a_response_to_this_context() -> None:
    item = await project_activity_fact(
        response(),
        context_id=CONTEXT,
        high_water=LogPosition(4),
        facts=ExactFacts(request(context_id=ContextId("foreign"))),
    )
    assert item is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "parent",
    [
        None,
        request(seq=5),
        request(channel_id=ChannelId("other")),
        result(2, "request"),
    ],
)
async def test_response_refuses_missing_future_wrong_channel_or_wrong_type_parent(
    parent: PositionedMessage | None,
) -> None:
    facts = ExactFacts() if parent is None else ExactFacts(parent)
    with pytest.raises(ValueError):
        await project_activity_fact(
            response(), context_id=CONTEXT, high_water=LogPosition(4), facts=facts
        )


@pytest.mark.anyio
async def test_started_step_is_activity_without_claiming_completed_work() -> None:
    step = StepProjection(
        context_id=CONTEXT,
        run_id=RunId("run"),
        step_id=StepId("step"),
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("started"),
        started_at=OccurredAt(3),
        inbox_message_ids=(),
    )
    fact = (
        LogPosition(3),
        SchemaVersion(1),
        Message(
            meta=MessageMeta(
                id=MessageId("started"),
                name=STEP_STARTED,
                at=OccurredAt(3),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
            ),
            data=StepStarted(step=step),
        ),
    )
    item = await project_activity_fact(
        fact, context_id=CONTEXT, high_water=LogPosition(3), facts=ExactFacts()
    )
    assert isinstance(item, DashboardWorkActivityStep)
    assert (item.run_id, item.step_id, item.step_seq) == (
        RunId("run"),
        StepId("step"),
        0,
    )
    assert item.terminal is None
    assert item.intent_summary is None
    assert item.work_item_ids == ()


@pytest.mark.anyio
@pytest.mark.parametrize("high_water, included", [(4, False), (5, True)])
async def test_step_terminal_association_uses_its_exact_fact_position(
    high_water: int, included: bool
) -> None:
    step = StepProjection(
        context_id=CONTEXT,
        run_id=RunId("run"),
        step_id=StepId("step"),
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("started"),
        started_at=OccurredAt(3),
        inbox_message_ids=(),
    )
    started = (
        LogPosition(3),
        SchemaVersion(1),
        Message(
            meta=MessageMeta(
                id=MessageId("started"),
                name=STEP_STARTED,
                at=OccurredAt(3),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
            ),
            data=StepStarted(step=step),
        ),
    )
    terminal = (
        LogPosition(5),
        SchemaVersion(1 if included else 2),
        Message(
            meta=MessageMeta(
                id=derive_step_terminal_message_id(MessageId("started")),
                name=STEP_EXIT_RECORDED,
                at=OccurredAt(1),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
            ),
            data=StepExitRecorded(
                context_id=CONTEXT,
                run_id=RunId("run"),
                step_id=StepId("step"),
                attempt=AttemptOrdinal(1),
                terminal=StepTerminal(
                    kind=StepTerminalKind.CANCELLED,
                    output=None,
                    error=None,
                    cancellation_reason=CancellationReason.USER_REQUESTED,
                    cancellation_mode=CancellationMode.HARD,
                ),
                execution=None,
                transition=RunContinue(),
                phase=RunPhase.CANCELLED,
            ),
        ),
    )
    item = await project_activity_fact(
        started,
        context_id=CONTEXT,
        high_water=LogPosition(high_water),
        facts=ExactFacts(terminal),
    )
    assert isinstance(item, DashboardWorkActivityStep)
    assert item.message_id == MessageId("started")
    assert item.recorded_at == OccurredAt(3)
    if included:
        assert item.terminal is not None
        assert item.terminal.kind is ObservedStepTerminalKind.CANCELLED
        assert item.terminal.source_seq == 5
        outcome = await project_activity_fact(
            terminal,
            context_id=CONTEXT,
            high_water=LogPosition(5),
            facts=ExactFacts(work_ids=(WorkItemId("recorded-work"),)),
        )
        assert isinstance(outcome, DashboardWorkActivityStepOutcome)
        assert outcome.recorded_at == OccurredAt(1)
        assert outcome.source_seq == 5
        assert outcome.terminal.kind is ObservedStepTerminalKind.CANCELLED
        assert outcome.detail.step_id == step.step_id
        assert outcome.work_item_ids == (WorkItemId("recorded-work"),)
        assert (
            outcome.associations.plans.availability
            is DashboardWorkActivityAssociationAvailability.UNAVAILABLE
        )
    else:
        assert item.terminal is None


@pytest.mark.anyio
async def test_creation_request_and_actual_event_facts_keep_distinct_exact_destinations() -> (
    None
):
    source = TimerEventValue(
        schedule_id=ScheduleId("timer"),
        fired_at=OccurredAt(1),
        fire_ordinal=FireOrdinal(1),
    )
    creation = fact(
        CONTEXT_OPENED,
        ContextOpened(
            context_id=CONTEXT,
            provisioning_message_id=MessageId("provisioned"),
            responsible_endpoint_id=context_endpoint_id(str(CONTEXT)),
        ),
        identity="opened",
    )
    fired = fact(
        EVENT_FIRED,
        EventFired(
            subscription_id=SubscriptionId("rule"),
            source=source,
            action=MsgActionSpec(text="Message action"),
        ),
        identity="fired",
    )
    rejected = fact(
        EVENT_SOURCE_CONDITION_FAILED,
        EventSourceConditionFailed(
            subscription_id=SubscriptionId("rule"),
            source=source,
            reason=ConditionRejection.EVALUATION_FAILED,
            detail="Condition could not be evaluated",
        ),
        identity="rejected",
    )
    creation_item = await project_activity_fact(
        creation, context_id=CONTEXT, high_water=LogPosition(2), facts=ExactFacts()
    )
    request_item = await project_activity_fact(
        request(), context_id=CONTEXT, high_water=LogPosition(2), facts=ExactFacts()
    )
    fired_item = await project_activity_fact(
        fired, context_id=CONTEXT, high_water=LogPosition(2), facts=ExactFacts()
    )
    rejected_item = await project_activity_fact(
        rejected, context_id=CONTEXT, high_water=LogPosition(2), facts=ExactFacts()
    )
    assert isinstance(creation_item, DashboardWorkActivityCreation)
    assert creation_item.detail.message_id == MessageId("opened")
    assert isinstance(request_item, DashboardWorkActivityInteractionRequest)
    assert request_item.title == "Input needed"
    assert request_item.current_handling is None
    assert isinstance(fired_item, DashboardWorkActivityEventFired)
    assert isinstance(rejected_item, DashboardWorkActivityEventSourceRejected)
    assert (fired_item.detail.activity_id, rejected_item.detail.activity_id) == (
        MessageId("fired"),
        MessageId("rejected"),
    )
    assert (
        fired_item.associations.plans.availability
        is DashboardWorkActivityAssociationAvailability.UNAVAILABLE
    )


class _AnsweredFacts(ExactFacts):
    def request_handling(
        self, message_id: MessageId, run_id: RunId
    ) -> InteractionRequestLifecycleState:
        assert (message_id, run_id) == (MessageId("request"), RunId("run"))
        return InteractionRequestLifecycleState.ANSWERED


@pytest.mark.anyio
async def test_current_request_handling_comes_from_the_reader_when_it_is_exposed() -> (
    None
):
    item = await project_activity_fact(
        request(), context_id=CONTEXT, high_water=LogPosition(2), facts=_AnsweredFacts()
    )
    assert isinstance(item, DashboardWorkActivityInteractionRequest)
    assert item.current_handling is InteractionRequestLifecycleState.ANSWERED


@pytest.mark.anyio
async def test_secret_answer_summary_only_states_whether_information_was_provided() -> (
    None
):
    parent = request()
    parent_payload = parent[2].data
    assert isinstance(parent_payload, MessagePosted)
    secret_request = InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=CONTEXT,
        run_id=RunId("run"),
        request=CollectSecretRequest(
            intent=InteractionIntent.COLLECT_SECRET,
            title="Credential needed",
            body="Provide credential",
            fields=(SecretField(key="credential", label="Credential"),),
        ),
    )
    typed_parent = (
        parent[0],
        parent[1],
        Message(
            meta=parent[2].meta,
            data=parent_payload.model_copy(update={"content": secret_request}),
        ),
    )
    posted = response()
    response_payload = posted[2].data
    assert isinstance(response_payload, MessagePosted)
    secret_response = InteractionResponseContent(
        kind=MessageContentKind.INTERACTION_RESPONSE,
        response=CollectSecretResponse(
            intent=InteractionIntent.COLLECT_SECRET,
            answers=(
                SecretReferenceAnswer(
                    field_key="credential",
                    secret_name="private-token-name",  # pragma: allowlist secret
                    secret_revision="private-revision",  # pragma: allowlist secret
                ),
            ),
            scope=OwnerScopeKind.CONTEXT,
            comment="private comment",
        ),
    )
    typed_response = (
        posted[0],
        posted[1],
        Message(
            meta=posted[2].meta,
            data=response_payload.model_copy(update={"content": secret_response}),
        ),
    )
    item = await project_activity_fact(
        typed_response,
        context_id=CONTEXT,
        high_water=LogPosition(4),
        facts=ExactFacts(typed_parent),
    )
    assert isinstance(item, DashboardWorkActivityInteractionResponse)
    assert item.summary.model_dump(mode="json") == DashboardWorkActivitySecretSummary(
        rejected=False
    ).model_dump(mode="json")


@pytest.mark.anyio
async def test_submitted_result_retains_its_single_work_item_association() -> None:
    submitted = await project_activity_fact(
        result(1, "submission"),
        context_id=CONTEXT,
        high_water=LogPosition(1),
        facts=ExactFacts(),
    )
    assert isinstance(submitted, DashboardWorkActivityResultSubmission)
    assert (
        submitted.associations.plans.availability
        is DashboardWorkActivityAssociationAvailability.AVAILABLE
    )
    assert tuple(
        ref.work_item_id for ref in submitted.associations.plans.references
    ) == (WorkItemId("result-work"),)
    assert submitted.work_item_id == WorkItemId("result-work")
    assert submitted.associations.results.references[0].result_id == MessageId(
        "submission"
    )


@pytest.mark.anyio
async def test_invalid_activity_schema_is_refused() -> None:
    original = result(1, "first")
    with pytest.raises(ValueError):
        await project_activity_fact(
            (original[0], SchemaVersion(0), original[2]),
            context_id=CONTEXT,
            high_water=LogPosition(2),
            facts=ExactFacts(),
        )


@pytest.mark.anyio
async def test_terminal_execution_with_another_runtime_origin_is_refused() -> None:
    started = fact(
        STEP_STARTED,
        StepStarted(
            step=StepProjection(
                context_id=CONTEXT,
                run_id=RunId("run"),
                step_id=StepId("step"),
                seq=StepSeq(0),
                attempt=AttemptOrdinal(1),
                started_message_id=MessageId("started"),
                started_at=OccurredAt(1),
                inbox_message_ids=(),
            )
        ),
        identity="started",
    )
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=CONTEXT, run_id=RunId("foreign-run"), step_id=StepId("step")
        ),
        canonical_code="pass",
        intent_summary="Foreign summary",
        execution_result=None,
        text_output=StepTextOutput(),
    )
    terminal = fact(
        STEP_EXIT_RECORDED,
        StepExitRecorded(
            context_id=CONTEXT,
            run_id=RunId("run"),
            step_id=StepId("step"),
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.CANCELLED,
                output=None,
                error=None,
                cancellation_reason=CancellationReason.USER_REQUESTED,
                cancellation_mode=CancellationMode.HARD,
            ),
            execution=execution,
            transition=RunContinue(),
            phase=RunPhase.CANCELLED,
        ),
        identity=str(derive_step_terminal_message_id(MessageId("started"))),
        seq=2,
    )
    with pytest.raises(ValueError):
        await project_activity_fact(
            started,
            context_id=CONTEXT,
            high_water=LogPosition(2),
            facts=ExactFacts(terminal),
        )


WORK = WorkItemId("report")


def _work_fact(name: MessageName, payload: BaseModel, *, identity: str, seq: int):
    return fact(name, payload, identity=identity, seq=seq)


@pytest.mark.anyio
async def test_a_work_change_names_its_plan_item_by_its_recorded_goal() -> None:
    completed = _work_fact(
        parse_message_name("work.completed"),
        WorkCompleted(work_item_id=WORK),
        identity="done",
        seq=5,
    )
    item = await project_activity_fact(
        completed,
        context_id=CONTEXT,
        high_water=LogPosition(5),
        facts=ExactFacts(goals={WORK: "Write the report"}),
    )
    assert isinstance(item, DashboardWorkActivityWorkChange)
    assert item.goal == "Write the report"
    assert item.wait is None


@pytest.mark.anyio
async def test_a_wait_and_its_resolution_state_what_was_awaited() -> None:
    awaited = SubscriptionId("event:file")
    source = FileEventSource(paths=("trigger.txt",))
    registered = _work_fact(
        parse_message_name("work.wait.registered"),
        WorkWaitRegistered(
            run_id=RunId("run"),
            work_item_id=WORK,
            wait=MessageWorkWait(
                matches=(
                    MessageMatch(reply_to=MessageId("request")),
                    subscription_handle_match(str(awaited)),
                ),
                deadline_at=OccurredAt(90),
            ),
        ),
        identity="registered",
        seq=6,
    )
    resolved = _work_fact(
        parse_message_name("work.wait.resolved"),
        WorkWaitResolved(
            work_item_id=WORK,
            registration_id=MessageId("registered"),
            resolution_ids=(MessageId("answer"),),
        ),
        identity="resolved",
        seq=9,
    )
    facts = ExactFacts(request(), registered, sources={awaited: source})
    expected = (
        DashboardWorkActivityWaitAnswer(
            request_kind=InteractionIntent.COLLECT_INPUT,
            request_message_id=MessageId("request"),
            title="Input needed",
        ),
        DashboardWorkActivityWaitEvent(
            event_id=awaited, source_kind=EventSourceKind.FILE, source=source
        ),
    )
    for positioned in (registered, resolved):
        item = await project_activity_fact(
            positioned, context_id=CONTEXT, high_water=LogPosition(9), facts=facts
        )
        assert isinstance(item, DashboardWorkActivityWorkChange)
        assert item.wait is not None
        assert item.wait.subjects == expected
        assert (item.wait.registered_at, item.wait.deadline_at) == (6, 90)


@pytest.mark.anyio
async def test_a_resolution_whose_registration_is_beyond_the_page_states_no_wait() -> (
    None
):
    resolved = _work_fact(
        parse_message_name("work.wait.resolved"),
        WorkWaitResolved(
            work_item_id=WORK,
            registration_id=MessageId("registered"),
            resolution_ids=(MessageId("answer"),),
        ),
        identity="resolved",
        seq=9,
    )
    item = await project_activity_fact(
        resolved,
        context_id=CONTEXT,
        high_water=LogPosition(9),
        facts=ExactFacts(goals={WORK: "Write the report"}),
    )
    assert isinstance(item, DashboardWorkActivityWorkChange)
    assert (item.goal, item.wait) == ("Write the report", None)


@pytest.mark.anyio
async def test_foreign_creation_does_not_publish_an_owner_fact() -> None:
    foreign = fact(
        CONTEXT_OPENED,
        ContextOpened(
            context_id=ContextId("foreign"),
            provisioning_message_id=MessageId("provisioned"),
            responsible_endpoint_id=context_endpoint_id("foreign"),
        ),
    )
    assert (
        await project_activity_fact(
            foreign, context_id=CONTEXT, high_water=LogPosition(1), facts=ExactFacts()
        )
        is None
    )


def _with_content(positioned: PositionedMessage, content: object) -> PositionedMessage:
    position, version, message = positioned
    assert isinstance(message.data, MessagePosted)
    data = message.data.model_copy(update={"content": content})
    return position, version, message.model_copy(update={"data": data})


_OPTIONS = (
    ChoiceOption(value="warm", label="Warm and nostalgic"),
    ChoiceOption(value="playful", label="Playful and witty"),
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("request_model", "response_model", "expected"),
    [
        (
            ChooseOneRequest(
                intent=InteractionIntent.CHOOSE_ONE,
                title="Tagline",
                body="Pick",
                question="Which?",
                options=_OPTIONS,
            ),
            ChooseOneResponse(
                intent=InteractionIntent.CHOOSE_ONE, selected_value="playful"
            ),
            DashboardWorkActivityChooseOneSummary(
                selected_label="Playful and witty", custom_text=""
            ),
        ),
        (
            ChooseOneRequest(
                intent=InteractionIntent.CHOOSE_ONE,
                title="Tagline",
                body="Pick",
                question="Which?",
                options=_OPTIONS,
            ),
            ChooseOneResponse(
                intent=InteractionIntent.CHOOSE_ONE, custom_text="Something else"
            ),
            DashboardWorkActivityChooseOneSummary(
                selected_label=None, custom_text="Something else"
            ),
        ),
        (
            ChooseManyRequest(
                intent=InteractionIntent.CHOOSE_MANY,
                title="Tagline",
                body="Pick",
                question="Which?",
                options=_OPTIONS,
            ),
            ChooseManyResponse(
                intent=InteractionIntent.CHOOSE_MANY,
                selected_values=("playful", "warm"),
            ),
            DashboardWorkActivityChooseManySummary(
                selected_labels=("Playful and witty", "Warm and nostalgic"),
                custom_text="",
            ),
        ),
    ],
)
async def test_a_choice_response_states_the_option_the_person_chose(
    request_model: ChooseOneRequest | ChooseManyRequest,
    response_model: ChooseOneResponse | ChooseManyResponse,
    expected: DashboardWorkActivityChooseOneSummary
    | DashboardWorkActivityChooseManySummary,
) -> None:
    posted_request = _with_content(
        request(),
        InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=CONTEXT,
            run_id=RunId("run"),
            request=request_model,
        ),
    )
    posted_response = _with_content(
        response(),
        InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE, response=response_model
        ),
    )
    item = await project_activity_fact(
        posted_response,
        context_id=CONTEXT,
        high_water=LogPosition(4),
        facts=ExactFacts(posted_request),
    )
    assert isinstance(item, DashboardWorkActivityInteractionResponse)
    assert item.summary == expected
