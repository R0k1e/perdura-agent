"""Native Context change-line values, audience, wake and projection contracts."""

from __future__ import annotations

import pytest
from helpers.context_definitions import context_commands, context_message_registry
from helpers.context_execution import bind_responsible, read_responsible
from helpers.conversation_state import validated_conversation_state
from helpers.inbox_eligibility import message_is_inbox_eligible
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    ContextMetadataChangeLine,
    PluginChangeLine,
    PluginChangeScope,
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
    context_changed_messages,
    line_addresses_context,
)
from perdura.kernel.context.code_run_definitions import INFERENCE_REQUEST_RECORDED
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.inference_admission import INFERENCE_TERMINATED
from perdura.kernel.context.interrupted_request import OpenModelRequest
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    CONTEXT_METADATA_CHANGED,
    ChangeContextMetadata,
    ContextMetadataChanged,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
)
from perdura.kernel.context.work.models import (
    WorkCompleted,
    WorkCreated,
    WorkStarted,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import (
    WorkItemDefinition,
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.context.work.state import WorkState
from perdura.kernel.context.work.transform import work_change_lines
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.execution.provider_calls import InterruptedCall
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import BaseModel, ValidationError

_OWNER = ContextId("task-line-owner")
_OTHER = ContextId("task-line-other")
_ITEM = WorkItemId("work-line-item")
_GOAL = "Draft the release note"


def _message(name: MessageName, data: BaseModel, *, message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:job-change"),
            ),
            at=OccurredAt(1.0),
        ),
        data=data,
    )


def _active_work() -> WorkState:
    return WorkState(
        items=(
            WorkItemRecord(
                work_item_id=_ITEM,
                context_id=_OWNER,
                goal=_GOAL,
                phase=WorkPhase.ACTIVE,
                origin=WorkItemOrigin.AGENT,
            ),
        )
    )


def test_a_work_line_reads_its_goal_from_the_fact_that_created_the_item() -> None:
    definition = WorkItemDefinition(
        work_item_id=_ITEM,
        context_id=_OWNER,
        goal=_GOAL,
        origin=WorkItemOrigin.MAINTENANCE,
    )
    batch = (
        _message(
            WORK_CREATED,
            WorkCreated(work_item=definition, initial_refs=()),
            message_id="work-created-1",
        ),
        _message(
            WORK_STARTED,
            WorkStarted(work_item_id=_ITEM),
            message_id="work-started-1",
        ),
    )

    lines = work_change_lines(batch, WorkState())

    assert all(isinstance(line, WorkChangeLine) for line in lines)
    assert tuple(
        (line.transition, line.goal, line.owner_context_id)
        for line in lines
        if isinstance(line, WorkChangeLine)
    ) == (
        (WorkChangeTransition.CREATED, _GOAL, _OWNER),
        (WorkChangeTransition.STARTED, _GOAL, _OWNER),
    )


def test_a_title_rename_preserves_the_goal_and_emits_its_metadata_fact() -> None:
    state = _context_state(with_step=True)
    definition = next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.name == CHANGE_CONTEXT_METADATA
    )
    (canonical,) = definition.decision(
        ChangeContextMetadata(
            context_id=state.record.context_id,
            expected_revision=state.record.revision,
            title="Renamed",
            message_id=MessageId("metadata-native"),
            occurred_at=OccurredAt(3),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:context-change"),
            ),
        ),
        state,
    )
    assert isinstance(canonical.data, ContextMetadataChanged)
    assert canonical.data.title == "Renamed"
    assert canonical.meta.name == CONTEXT_METADATA_CHANGED
    # A goal revision also ends the active Inference and records the model
    # request it had open; a rename does neither.
    assert definition.emitted_message_names == (
        CONTEXT_METADATA_CHANGED,
        INFERENCE_REQUEST_RECORDED,
        INFERENCE_TERMINATED,
    )
    changed = (
        context_message_registry()
        .resolve_current(canonical.meta.name)
        .reducer(state, canonical)
    )
    assert changed.record.instructions == state.record.instructions


def test_only_a_goal_revision_records_the_open_model_request() -> None:
    state, request = _asking_state()
    definition = _metadata_definition()
    revision = _instructions_request(state, "Draft the announcement")

    revised = definition.decision(revision, state, request)
    renamed = definition.decision(
        revision.model_copy(update={"title": "Renamed", "instructions": None}),
        state,
        request,
    )

    assert [message.meta.name for message in revised] == [
        CONTEXT_METADATA_CHANGED,
        INFERENCE_REQUEST_RECORDED,
        INFERENCE_TERMINATED,
    ]
    assert revised[1].data == request.record(_OWNER)
    assert [message.meta.name for message in renamed] == [CONTEXT_METADATA_CHANGED]


def _asking_state() -> tuple[ContextState, OpenModelRequest]:
    """A Context whose active Inference waits for its first provider call."""

    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_OWNER,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Context",
                instructions=_GOAL,
                opened_message_id=MessageId("opened"),
            ),
        )
    )
    origin = ContextInferenceOrigin(
        operation_id=OperationId("asking"), input_message_id=MessageId("input")
    )
    admission = InferenceAdmission(
        context_id=_OWNER,
        origin=origin,
        admission_message_id=MessageId("admitted"),
        admitted_at=OccurredAt(2),
        request_message_id=MessageId("input"),
        configuration_ref=configuration_ref(
            resolve_context(ContextLineage(nodes=(state.record,)))
        ),
        request_flags=RequestFlags(),
        permission_goal_epoch=0,
        goal_revision=0,
        responsible_endpoint_id=context_endpoint_id(_OWNER),
        lifecycle=InferenceLifecycle(phase=InferencePhase.QUEUED),
    )
    return state.model_copy(
        update={"code_runs": state.code_runs.with_inference_admission(admission)}
    ), OpenModelRequest(
        origin=origin,
        turn=0,
        requested_at=OccurredAt(3),
        interrupted=InterruptedCall(usage=None),
    )


def _metadata_definition():
    return next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.name == CHANGE_CONTEXT_METADATA
    )


def _instructions_request(
    state: ContextState, instructions: str, *, title: str | None = None
):
    return ChangeContextMetadata(
        context_id=state.record.context_id,
        expected_revision=state.record.revision,
        title=title,
        instructions=instructions,
        message_id=MessageId("instructions-revision"),
        occurred_at=OccurredAt(4),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:context-change"),
        ),
    )


def test_unchanged_instructions_are_refused_and_a_title_only_fact_stays_unpublished() -> (
    None
):
    state = _context_state(with_step=True)
    definition = _metadata_definition()
    with pytest.raises(ContextCommandRefused, match="unchanged"):
        definition.decision(_instructions_request(state, _GOAL), state)
    (title_only,) = definition.decision(
        ChangeContextMetadata(
            context_id=state.record.context_id,
            expected_revision=state.record.revision,
            title="Renamed",
            message_id=MessageId("title-only"),
            occurred_at=OccurredAt(5),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:context-change"),
            ),
        ),
        state,
    )
    assert isinstance(title_only.data, ContextMetadataChanged)
    assert title_only.data.instructions == _GOAL
    assert title_only.data.previous_instructions is None
    assert (
        message_is_inbox_eligible(
            state,
            state.runs[-1],
            context_message_registry()
            .resolve_current(CONTEXT_METADATA_CHANGED)
            .schema_version,
            title_only,
            context_message_registry(),
        )
        is False
    )
    empty_goal = state.model_copy(
        update={"record": state.record.model_copy(update={"instructions": ""})}
    )
    (title_on_empty,) = definition.decision(
        ChangeContextMetadata(
            context_id=empty_goal.record.context_id,
            expected_revision=empty_goal.record.revision,
            title="My assistant",
            message_id=MessageId("title-on-empty"),
            occurred_at=OccurredAt(6),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:context-change"),
            ),
        ),
        empty_goal,
    )
    assert isinstance(title_on_empty.data, ContextMetadataChanged)
    assert title_on_empty.data.instructions == ""
    assert title_on_empty.data.previous_instructions is None
    assert (
        message_is_inbox_eligible(
            empty_goal,
            empty_goal.runs[-1],
            context_message_registry()
            .resolve_current(CONTEXT_METADATA_CHANGED)
            .schema_version,
            title_on_empty,
            context_message_registry(),
        )
        is False
    )


def test_an_addressed_plugin_line_reaches_only_its_context() -> None:
    line = PluginChangeLine(
        plugin=PluginName("im"),
        scope=PluginChangeScope.TASK,
        context_id=_OWNER,
    )

    assert line_addresses_context(line, _OWNER) is True
    assert line_addresses_context(line, _OTHER) is False


def test_lines_of_one_fact_must_address_the_same_audience() -> None:
    with pytest.raises(ValidationError, match="same audience"):
        ContextChanged(
            lines=(
                ContextMetadataChangeLine(),
                PluginChangeLine(
                    plugin=PluginName("im"),
                    scope=PluginChangeScope.TASK,
                    context_id=_OWNER,
                ),
            )
        )


def test_no_summarised_change_mints_no_fact_and_the_id_is_derived_once() -> None:
    started = _message(
        WORK_STARTED,
        WorkStarted(work_item_id=_ITEM),
        message_id="work-started-idempotent",
    )
    lines = work_change_lines((started,), _active_work())

    assert context_changed_messages((started,), ()) == ()
    first = context_changed_messages((started,), lines)
    second = context_changed_messages((started,), lines)
    assert len(first) == 1
    assert first[0].meta.id == second[0].meta.id
    assert first[0].meta.caused_by == started.meta.id
    assert first[0].meta.at == started.meta.at
    assert first[0].meta.name == CONTEXT_CHANGED


def _definition(origin: WorkItemOrigin) -> WorkItemDefinition:
    return WorkItemDefinition(
        work_item_id=_ITEM,
        context_id=_OWNER,
        goal=_GOAL,
        origin=origin,
    )


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        (WorkItemOrigin.AGENT, WorkChangeCause.OWNER_CALL),
        (WorkItemOrigin.RUNTIME, WorkChangeCause.RUNTIME),
        (WorkItemOrigin.MAINTENANCE, WorkChangeCause.RUNTIME),
    ],
)
def test_a_create_line_is_caused_by_whoever_the_work_item_says_created_it(
    origin: WorkItemOrigin,
    expected: WorkChangeCause,
) -> None:
    created = _message(
        WORK_CREATED,
        WorkCreated(work_item=_definition(origin), initial_refs=()),
        message_id="work-created-cause",
    )

    (line,) = work_change_lines((created,), WorkState())

    assert isinstance(line, WorkChangeLine)
    assert line.cause is expected


@pytest.mark.parametrize(
    "name,payload", [(WORK_STARTED, WorkStarted), (WORK_COMPLETED, WorkCompleted)]
)
def test_a_start_or_completion_of_an_earlier_item_is_the_owners_own_call(
    name: MessageName, payload: type[WorkStarted] | type[WorkCompleted]
) -> None:
    lines = work_change_lines(
        (
            _message(
                name,
                payload(work_item_id=_ITEM),
                message_id="work-started-cause",
            ),
        ),
        WorkState(
            items=(
                WorkItemRecord(
                    work_item_id=_ITEM,
                    context_id=_OWNER,
                    goal=_GOAL,
                    phase=WorkPhase.ACTIVE,
                    origin=WorkItemOrigin.RUNTIME,
                ),
            )
        ),
    )

    assert [line.cause for line in lines if isinstance(line, WorkChangeLine)] == [
        WorkChangeCause.OWNER_CALL
    ]


def test_a_batch_that_creates_and_starts_for_the_runtime_is_runtime_caused() -> None:
    batch = (
        _message(
            WORK_CREATED,
            WorkCreated(
                work_item=_definition(WorkItemOrigin.MAINTENANCE), initial_refs=()
            ),
            message_id="work-created-maintenance",
        ),
        _message(
            WORK_STARTED,
            WorkStarted(work_item_id=_ITEM),
            message_id="work-started-maintenance",
        ),
    )

    lines = work_change_lines(batch, WorkState())

    assert {line.cause for line in lines if isinstance(line, WorkChangeLine)} == {
        WorkChangeCause.RUNTIME
    }


def test_an_owner_caused_line_addresses_no_context_and_a_runtime_line_its_owner() -> (
    None
):
    for transition in WorkChangeTransition:
        owner_caused = WorkChangeLine(
            transition=transition,
            goal=_GOAL,
            owner_context_id=_OWNER,
            cause=WorkChangeCause.OWNER_CALL,
        )
        runtime_caused = owner_caused.model_copy(
            update={"cause": WorkChangeCause.RUNTIME}
        )

        assert line_addresses_context(owner_caused, _OWNER) is False
        assert line_addresses_context(owner_caused, _OTHER) is False
        assert line_addresses_context(runtime_caused, _OWNER) is True
        assert line_addresses_context(runtime_caused, _OTHER) is False


def test_a_native_line_without_cause_defaults_to_runtime_and_is_addressed() -> None:
    recorded = {
        "kind": "work",
        "transition": "started",
        "goal": _GOAL,
        "owner_context_id": str(_OWNER),
    }

    line = WorkChangeLine.model_validate(recorded)

    assert line.cause is WorkChangeCause.RUNTIME
    assert line_addresses_context(line, _OWNER) is True


def test_lines_of_one_fact_must_share_one_cause() -> None:
    with pytest.raises(ValidationError, match="same cause"):
        ContextChanged(
            lines=(
                WorkChangeLine(
                    transition=WorkChangeTransition.STARTED,
                    goal=_GOAL,
                    owner_context_id=_OWNER,
                    cause=WorkChangeCause.OWNER_CALL,
                ),
                WorkChangeLine(
                    transition=WorkChangeTransition.CREATED,
                    goal=_GOAL,
                    owner_context_id=_OWNER,
                    cause=WorkChangeCause.RUNTIME,
                ),
            )
        )


def _context_state(*, with_step: bool) -> ContextState:
    """Typed predicate fixture; actual HTTP/Actor/SQLite writes live separately."""
    initial = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_OWNER,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Context",
                instructions=_GOAL,
                opened_message_id=MessageId("opened"),
            ),
        )
    )
    lineage = ContextLineage(nodes=(initial.record,))
    state = admit_run(
        initial,
        RunInvocation(
            context_id=_OWNER,
            run_id=RunId("run-line-owner"),
            operation_id=OperationId("invoke-line-owner"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )
    run = state.runs[0]
    step_id = StepId("step-0")
    step_ids = (step_id,) if with_step else ()
    run = run.model_copy(
        update={
            "phase": RunPhase.RUNNING,
            "attempt": AttemptOrdinal(1),
            "step_ids": step_ids,
        }
    )
    steps = (
        (
            StepProjection(
                context_id=_OWNER,
                run_id=run.invocation.run_id,
                step_id=step_id,
                seq=StepSeq(0),
                attempt=AttemptOrdinal(1),
                started_message_id=MessageId("step-started"),
                started_at=OccurredAt(2),
                inbox_message_ids=(),
            ),
        )
        if with_step
        else ()
    )
    return validated_conversation_state(state, {"runs": (run,), "steps": steps})
