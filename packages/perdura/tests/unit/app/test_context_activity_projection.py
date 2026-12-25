"""Activity summaries read exact immutable facts without current-state replay."""

from __future__ import annotations

import pytest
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
from perdura.abi.plugin.channel import (
    InteractionDeliveryErrorView,
    InteractionRequestLifecycleState,
    InteractionRequestLifecycleView,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.events import (
    FileEventSource,
    FireOrdinal,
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
    InteractionRequest,
    InteractionResponse,
    SecretField,
    SecretReferenceAnswer,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.resource_attachment import SubmittedResource
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.context_activity_projection import (
    project_activity_fact,
)
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityAssociationAvailability,
    DashboardWorkActivityChooseManySummary,
    DashboardWorkActivityChooseOneSummary,
    DashboardWorkActivityCodeRun,
    DashboardWorkActivityCodeRunOutcome,
    DashboardWorkActivityCreation,
    DashboardWorkActivityEventFired,
    DashboardWorkActivityEventSourceRejected,
    DashboardWorkActivityInputSummary,
    DashboardWorkActivityInteractionRequest,
    DashboardWorkActivityInteractionResponse,
    DashboardWorkActivityResultSubmission,
    DashboardWorkActivitySecretSummary,
    DashboardWorkActivityTrigger,
    DashboardWorkActivityWorkChange,
)
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunId,
    DashboardCodeRunOrigin,
    DashboardCodeRunStatus,
)
from perdura.kernel.communication.message_commands import new_post
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
)
from perdura.kernel.context.events.models import EventFired, EventSourceConditionFailed
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.messages import (
    CONTEXT_OPENED,
    ContextOpened,
)
from perdura.kernel.context.work.messages import WORK_COMPLETED
from perdura.kernel.context.work.models import (
    WorkCompleted,
    WorkResultVersion,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    CancellationMode,
    CancellationReason,
    StepTerminal,
    StepTerminalKind,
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
    InferenceAddress,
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
        work_ids: tuple[WorkItemId, ...] = (),
        goals: dict[WorkItemId, str] | None = None,
        sources: dict[SubscriptionId, FileEventSource] | None = None,
        code_runs: tuple[CodeRunFact, ...] = (),
        messages: tuple[PostedCommunicationMessage, ...] = (),
    ) -> None:
        self.messages = {item.message_id: item for item in messages}
        self.facts = {fact[2].meta.id: fact for fact in facts}
        self.read_count = 0
        self.work_ids = work_ids
        self.goals = goals or {}
        self.sources = sources or {}
        self.code_runs = {str(item.code_run_id): item for item in code_runs}

    async def event_occurrence(self, message_id: MessageId) -> EventOccurrence:
        return EventOccurrence(
            message_id=message_id,
            subscription_id=SubscriptionId("rule"),
            occurred_at=OccurredAt(1),
            source=TimerEventValue(
                schedule_id=ScheduleId("timer"),
                fired_at=OccurredAt(1),
                fire_ordinal=FireOrdinal(1),
            ),
        )

    async def posted_message(
        self, message_id: MessageId
    ) -> PostedCommunicationMessage | None:
        return self.messages.get(message_id)

    async def work_goal(self, work_item_id: WorkItemId) -> str | None:
        return self.goals.get(work_item_id)

    async def resource_media_type(self, resource_id: ResourceId) -> str | None:
        return None

    async def request_handling(
        self, message_id: MessageId, content: InteractionRequestContent
    ) -> InteractionRequestLifecycleView | None:
        return None

    async def inference_wake_message_id(
        self, run_id: InferenceAddress
    ) -> MessageId | None:
        return None

    async def code_run(self, code_run_id: str) -> CodeRunFact | None:
        return self.code_runs.get(code_run_id)

    async def work_change_source(
        self, work_item_id: WorkItemId, name: MessageName, recorded_at: OccurredAt
    ) -> CodeRunFact | None:
        return None

    async def returned_inference(
        self, run_id: InferenceAddress, position: LogPosition
    ) -> tuple[str, DashboardWorkActivityTrigger, bool, int]:
        raise AssertionError("No Inference returns in these facts")

    async def waits_for_code(
        self, inference_id: OperationId, recorded_at: OccurredAt
    ) -> bool:
        return False

    async def event_source(
        self, event_id: SubscriptionId
    ) -> TimerEventSource | FileEventSource | None:
        return self.sources.get(event_id)

    async def work_item_ids(
        self, fact: CodeRunFact, high_water: LogPosition
    ) -> tuple[WorkItemId, ...]:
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


def _posted(seq: int, message: PostedCommunicationMessage) -> PositionedMessage:
    return (
        LogPosition(seq),
        SchemaVersion(1),
        Message(
            meta=MessageMeta(
                id=message.message_id,
                name=MESSAGE_POSTED,
                at=message.occurred_at,
                reply_to=message.reply_to,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
            ),
            data=MessagePosted(channel_id=message.channel_id),
        ),
    )


def _asked(
    request: InteractionRequest | None = None,
    *,
    context_id: ContextId = CONTEXT,
    channel_id: ChannelId = CHANNEL,
) -> PostedCommunicationMessage:
    return new_post(
        MessageId("request"),
        channel_id=channel_id,
        sender=context_endpoint_id(str(context_id)),
        at=OccurredAt(2),
        says=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=context_id,
            run_id=RunId("run"),
            request=request
            or CollectInputRequest(
                intent=InteractionIntent.COLLECT_INPUT,
                title="Input needed",
                body="Explain",
                fields=(InputField(key="private", label="Answer"),),
            ),
        ),
    ).message


def _answered(
    response: InteractionResponse | None = None,
) -> PostedCommunicationMessage:
    return new_post(
        MessageId("response"),
        channel_id=CHANNEL,
        sender=dashboard_endpoint_id(str(CONTEXT)),
        at=OccurredAt(4),
        reply_to=MessageId("request"),
        says=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=response
            or CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="private", value="sensitive input"),),
                comment="sensitive comment",
            ),
        ),
    ).message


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
    asked, answered = _asked(), _answered()
    posted_response, posted_request = _posted(4, answered), _posted(2, asked)
    item = await project_activity_fact(
        (posted_response[0], SchemaVersion(stored_version), posted_response[2]),
        context_id=CONTEXT,
        high_water=LogPosition(4),
        facts=ExactFacts(
            (posted_request[0], SchemaVersion(stored_version), posted_request[2]),
            messages=(asked, answered),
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
    asked, answered = _asked(context_id=ContextId("foreign")), _answered()
    item = await project_activity_fact(
        _posted(4, answered),
        context_id=CONTEXT,
        high_water=LogPosition(4),
        facts=ExactFacts(_posted(2, asked), messages=(asked, answered)),
    )
    assert item is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("parent", "asked"),
    [
        (None, None),
        (_posted(5, _asked()), _asked()),
        (
            _posted(2, _asked(channel_id=ChannelId("other"))),
            _asked(channel_id=ChannelId("other")),
        ),
        (result(2, "request"), None),
    ],
)
async def test_response_refuses_missing_future_wrong_channel_or_wrong_type_parent(
    parent: PositionedMessage | None, asked: PostedCommunicationMessage | None
) -> None:
    answered = _answered()
    facts = ExactFacts(
        *(() if parent is None else (parent,)),
        messages=(answered,) if asked is None else (asked, answered),
    )
    with pytest.raises(ValueError):
        await project_activity_fact(
            _posted(4, answered),
            context_id=CONTEXT,
            high_water=LogPosition(4),
            facts=facts,
        )


def _recorded_step(
    *,
    ended: bool,
) -> tuple[CodeRunFact, PositionedMessage, PositionedMessage]:
    """A cancelled Step's CodeRun and the facts that recorded it."""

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
    ended_id = MessageId("ended")
    started = fact(STEP_STARTED, StepStarted(step=step), identity="started", seq=3)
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
            execution=None,
            transition=RunContinue(),
            phase=RunPhase.CANCELLED,
        ),
        identity=str(ended_id),
        seq=5,
    )
    code_run = CodeRunFact(
        context_id=CONTEXT,
        code_run_id=DashboardCodeRunId("step"),
        number=0,
        inference_id=InferenceAddress("run"),
        origin=DashboardCodeRunOrigin.INFERENCE,
        title=None,
        status=DashboardCodeRunStatus.CANCELLED
        if ended
        else DashboardCodeRunStatus.RUNNING,
        submitted_message_id=MessageId("started"),
        submitted_at=OccurredAt(3),
        started_at=OccurredAt(3),
        settled_message_id=ended_id if ended else None,
        settled_at=OccurredAt(5) if ended else None,
        work_item_ids=(),
        error=None,
        execution_ms=None,
    )
    return code_run, started, terminal


@pytest.mark.anyio
async def test_a_started_code_run_is_activity_without_claiming_completed_work() -> None:
    code_run, started, _ = _recorded_step(ended=False)
    item = await project_activity_fact(
        started,
        context_id=CONTEXT,
        high_water=LogPosition(3),
        facts=ExactFacts(code_runs=(code_run,)),
    )
    assert isinstance(item, DashboardWorkActivityCodeRun)
    assert (item.inference_id, item.code_run_id, item.number) == (
        RunId("run"),
        "step",
        0,
    )
    assert item.terminal is None
    assert item.title is None
    assert item.work_item_ids == ()


@pytest.mark.anyio
@pytest.mark.parametrize("high_water, included", [(4, False), (5, True)])
async def test_a_code_run_shows_its_outcome_from_its_exact_fact_position(
    high_water: int, included: bool
) -> None:
    code_run, started, terminal = _recorded_step(ended=True)
    item = await project_activity_fact(
        started,
        context_id=CONTEXT,
        high_water=LogPosition(high_water),
        facts=ExactFacts(terminal, code_runs=(code_run,)),
    )
    assert isinstance(item, DashboardWorkActivityCodeRun)
    assert item.message_id == MessageId("started")
    assert item.recorded_at == OccurredAt(3)
    if not included:
        assert item.terminal is None
        return
    assert item.terminal is not None
    assert item.terminal.status is DashboardCodeRunStatus.CANCELLED
    assert item.terminal.source_seq == 5
    outcome = await project_activity_fact(
        terminal,
        context_id=CONTEXT,
        high_water=LogPosition(5),
        facts=ExactFacts(
            code_runs=(code_run,), work_ids=(WorkItemId("recorded-work"),)
        ),
    )
    assert isinstance(outcome, DashboardWorkActivityCodeRunOutcome)
    assert outcome.source_seq == 5
    assert outcome.terminal.status is DashboardCodeRunStatus.CANCELLED
    assert outcome.detail.code_run_id == "step"
    assert outcome.work_item_ids == (WorkItemId("recorded-work"),)


@pytest.mark.anyio
async def test_creation_request_and_actual_event_facts_keep_distinct_exact_destinations() -> (
    None
):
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
        ),
        identity="fired",
    )
    rejected = fact(
        EVENT_SOURCE_CONDITION_FAILED,
        EventSourceConditionFailed(
            subscription_id=SubscriptionId("rule"),
        ),
        identity="rejected",
    )
    creation_item = await project_activity_fact(
        creation, context_id=CONTEXT, high_water=LogPosition(2), facts=ExactFacts()
    )
    request_item = await project_activity_fact(
        _posted(2, _asked()),
        context_id=CONTEXT,
        high_water=LogPosition(2),
        facts=ExactFacts(messages=(_asked(),)),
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


class _HandledFacts(ExactFacts):
    def __init__(self, handling: InteractionRequestLifecycleView) -> None:
        super().__init__(messages=(_asked(),))
        self.handling = handling

    async def request_handling(
        self, message_id: MessageId, content: InteractionRequestContent
    ) -> InteractionRequestLifecycleView:
        assert (message_id, content) == (MessageId("request"), _asked().content)
        return self.handling


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handling", "possibly_delivered"),
    [
        (
            InteractionRequestLifecycleView(
                state=InteractionRequestLifecycleState.ANSWERED
            ),
            False,
        ),
        (
            InteractionRequestLifecycleView(
                state=InteractionRequestLifecycleState.DELIVERY_FAILED,
                error=InteractionDeliveryErrorView(
                    category="timeout", detail="no answer", possibly_delivered=True
                ),
            ),
            True,
        ),
    ],
    ids=("answered", "unconfirmed"),
)
async def test_current_request_handling_comes_from_the_reader_when_it_is_exposed(
    handling: InteractionRequestLifecycleView, possibly_delivered: bool
) -> None:
    item = await project_activity_fact(
        _posted(2, _asked()),
        context_id=CONTEXT,
        high_water=LogPosition(2),
        facts=_HandledFacts(handling),
    )
    assert isinstance(item, DashboardWorkActivityInteractionRequest)
    assert item.current_handling is handling.state
    assert item.possibly_delivered is possibly_delivered


@pytest.mark.anyio
async def test_secret_answer_summary_only_states_whether_information_was_provided() -> (
    None
):
    asked = _asked(
        CollectSecretRequest(
            intent=InteractionIntent.COLLECT_SECRET,
            title="Credential needed",
            body="Provide credential",
            fields=(SecretField(key="credential", label="Credential"),),
        )
    )
    answered = _answered(
        CollectSecretResponse(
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
        )
    )
    item = await project_activity_fact(
        _posted(4, answered),
        context_id=CONTEXT,
        high_water=LogPosition(4),
        facts=ExactFacts(_posted(2, asked), messages=(asked, answered)),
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
    asked, answered = _asked(request_model), _answered(response_model)
    item = await project_activity_fact(
        _posted(4, answered),
        context_id=CONTEXT,
        high_water=LogPosition(4),
        facts=ExactFacts(_posted(2, asked), messages=(asked, answered)),
    )
    assert isinstance(item, DashboardWorkActivityInteractionResponse)
    assert item.summary == expected
