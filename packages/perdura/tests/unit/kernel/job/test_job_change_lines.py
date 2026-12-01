"""Native Context change-line values, audience, wake and projection contracts."""

from __future__ import annotations

import pytest
from helpers.context_definitions import context_commands, context_message_registry
from helpers.context_execution import bind_responsible, read_responsible
from helpers.conversation_state import validated_conversation_state
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    AgentViewContext,
)
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    ContextChangeKind,
    ContextChangeLine,
    ContextMetadataChangeLine,
    PluginChangeLine,
    PluginChangeScope,
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
    context_changed_messages,
    line_addresses_context,
    line_wakes_context,
)
from perdura.kernel.context.change_transform import (
    ContextChangedPresentation,
    ContextChangedProjection,
    ContextChangeEntry,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.goal import ContextGoalReturned
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    CONTEXT_METADATA_CHANGED,
    ChangeContextMetadata,
    ContextMetadataChanged,
)
from perdura.kernel.context.metadata_transform import GoalRevisedPresentation
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
    WORK_WAIT_DEADLINE_NOTICED,
    WORK_WAIT_RESOLVED,
)
from perdura.kernel.context.work.models import (
    WorkCompleted,
    WorkCreated,
    WorkStarted,
    WorkWaitDeadlineNoticed,
    WorkWaitResolved,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import (
    WorkItemDefinition,
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.context.work.state import WorkState
from perdura.kernel.context.work.transform import work_change_lines
from perdura.kernel.context.work.wait import WorkWaitWakeReason
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.run.inbox_projection import message_is_inbox_eligible
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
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
_REGISTRATION = MessageId("work-line-registration")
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


def _entry(line: ContextChangeLine) -> ContextChangeEntry:
    projection = ContextChangedProjection.model_validate(
        ContextChangedPresentation()(
            _message(
                CONTEXT_CHANGED, ContextChanged(lines=(line,)), message_id="change-1"
            ),
            AgentViewContext(),
        ).data
    )
    return projection.lines[0]


def _entry_fields(line: ContextChangeLine) -> frozenset[str]:
    return frozenset(
        name for name, value in _entry(line).model_dump().items() if value is not None
    )


def test_a_work_line_names_the_goal_and_none_of_the_completion_payload() -> None:
    completed = _message(
        WORK_COMPLETED,
        WorkCompleted(work_item_id=_ITEM),
        message_id="work-completed-1",
    )

    lines = work_change_lines((completed,), _active_work())

    assert lines == (
        WorkChangeLine(
            transition=WorkChangeTransition.COMPLETED,
            goal=_GOAL,
            owner_context_id=_OWNER,
            cause=WorkChangeCause.OWNER_CALL,
        ),
    )
    assert _entry_fields(lines[0]) == frozenset({"change", "transition", "goal"})
    assert (
        _entry_fields(lines[0]) & frozenset(WorkCompleted.model_fields) == frozenset()
    )


def test_a_wait_outcome_line_names_its_wait_and_renders_neither_identity() -> None:
    resolved = _message(
        WORK_WAIT_RESOLVED,
        WorkWaitResolved(
            work_item_id=_ITEM,
            registration_id=_REGISTRATION,
            resolution_ids=(MessageId("work-wait-resolution-1"),),
            wake_reason=WorkWaitWakeReason.TIMEOUT,
        ),
        message_id="work-wait-resolved-1",
    )
    noticed = _message(
        WORK_WAIT_DEADLINE_NOTICED,
        WorkWaitDeadlineNoticed(work_item_id=_ITEM, registration_id=_REGISTRATION),
        message_id="work-wait-deadline-noticed-1",
    )
    started = _message(
        WORK_STARTED,
        WorkStarted(work_item_id=_ITEM),
        message_id="work-started-wait-identity",
    )

    lines = work_change_lines((resolved, noticed, started), _active_work())

    assert all(isinstance(line, WorkChangeLine) for line in lines)
    assert [
        (line.work_item_id, line.registration_id)
        for line in lines
        if isinstance(line, WorkChangeLine)
    ] == [
        (_ITEM, _REGISTRATION),
        (_ITEM, _REGISTRATION),
        (None, None),
    ]
    for line in lines[:2]:
        names_no_wait = line.model_copy(
            update={"work_item_id": None, "registration_id": None}
        )
        assert _entry(line) == _entry(names_no_wait)


@pytest.mark.parametrize(
    "line_fields",
    [
        {"work_item_id": _ITEM},
        {"registration_id": _REGISTRATION},
        {
            "transition": WorkChangeTransition.STARTED,
            "work_item_id": _ITEM,
            "registration_id": _REGISTRATION,
        },
    ],
)
def test_half_a_wait_identity_and_a_lifecycle_one_are_unrepresentable(
    line_fields: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        WorkChangeLine.model_validate(
            {
                "transition": WorkChangeTransition.WAIT_RESOLVED,
                "goal": _GOAL,
                "owner_context_id": _OWNER,
                **line_fields,
            }
        )


def test_a_stored_until_wake_reason_is_refused() -> None:
    with pytest.raises(ValidationError):
        WorkChangeLine.model_validate(
            {
                "kind": "work",
                "transition": "wait_resolved",
                "goal": _GOAL,
                "owner_context_id": str(_OWNER),
                "wake_reason": "until",
            }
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


def test_a_plugin_line_names_the_plugin_and_not_its_binding_identity() -> None:
    binding = PluginBinding(
        name=PluginName("web"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("binding-1"),
    )
    lines = (
        PluginChangeLine(plugin=binding.name, scope=PluginChangeScope.JOB),
        PluginChangeLine(
            plugin=binding.name, scope=PluginChangeScope.TASK, context_id=_OWNER
        ),
    )
    for line in lines:
        assert _entry_fields(line) == frozenset({"change", "plugin", "scope"})
        assert _entry(line).plugin == binding.name
        assert _entry(line).scope is line.scope
        private_binding_fields = frozenset(
            {"binding_message_id", "content_digest", "version", "context_id"}
        )
        assert _entry_fields(line).isdisjoint(private_binding_fields)


def test_a_title_rename_preserves_the_goal_and_emits_its_metadata_fact() -> None:
    state = _context_state(with_step=True)
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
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
    assert definition.emitted_message_names == (CONTEXT_METADATA_CHANGED,)
    changed = (
        context_message_registry()
        .resolve_current(canonical.meta.name)
        .reducer(state, canonical)
    )
    assert changed.record.goal == state.record.goal


def _metadata_definition():
    return next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.name == CHANGE_CONTEXT_METADATA
    )


def _goal_request(state: ContextState, goal: str, *, title: str | None = None):
    return ChangeContextMetadata(
        context_id=state.record.context_id,
        expected_revision=state.record.revision,
        title=title,
        goal=goal,
        message_id=MessageId("goal-revision"),
        occurred_at=OccurredAt(4),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:context-change"),
        ),
    )


def test_a_goal_revision_names_the_previous_text_and_reopens_a_settled_outcome() -> (
    None
):
    pending = _context_state(with_step=True)
    signature = pending.record.goal_signature
    settled = pending.model_copy(
        update={
            "record": pending.record.model_copy(
                update={
                    "goal_outcome": ContextGoalReturned(
                        message_id=MessageId("returned"),
                        occurred_at=OccurredAt(3),
                        execution_id=pending.runs[0].invocation.run_id,
                        step_id=pending.steps[0].step_id,
                        value=PythonValueRef(python_value_id=PythonValueId("a" * 64)),
                    )
                }
            )
        }
    )
    definition = _metadata_definition()
    (canonical,) = definition.decision(
        _goal_request(settled, "Revised release note"), settled
    )
    assert isinstance(canonical.data, ContextMetadataChanged)
    assert canonical.data.previous_goal == _GOAL
    assert canonical.data.goal == "Revised release note"
    assert canonical.data.title == settled.record.title
    projection = GoalRevisedPresentation()(canonical, AgentViewContext())
    assert projection.data == {
        "previous_goal": _GOAL,
        "goal": "Revised release note",
    }
    changed = (
        context_message_registry()
        .resolve_current(canonical.meta.name)
        .reducer(settled, canonical)
    )
    assert changed.record.goal == "Revised release note"
    assert changed.record.goal_outcome is None
    assert changed.record.goal_signature == signature
    assert changed.record.title == settled.record.title
    assert (
        message_is_inbox_eligible(
            pending,
            pending.runs[-1],
            context_message_registry()
            .resolve_current(CONTEXT_METADATA_CHANGED)
            .schema_version,
            canonical,
            context_message_registry(),
        )
        is True
    )


def test_an_unchanged_goal_is_refused_and_a_title_only_fact_stays_unpublished() -> None:
    state = _context_state(with_step=True)
    definition = _metadata_definition()
    with pytest.raises(ContextCommandRefused, match="unchanged"):
        definition.decision(_goal_request(state, _GOAL), state)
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
    assert title_only.data.goal == _GOAL
    assert title_only.data.previous_goal is None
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
        update={"record": state.record.model_copy(update={"goal": ""})}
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
    assert title_on_empty.data.goal == ""
    assert title_on_empty.data.previous_goal is None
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


@pytest.mark.parametrize(
    ("transition", "wakes_owner", "wakes_other"),
    [
        (WorkChangeTransition.CREATED, False, False),
        (WorkChangeTransition.STARTED, False, False),
        (WorkChangeTransition.COMPLETED, False, False),
        (WorkChangeTransition.CANCELLED, False, False),
        (WorkChangeTransition.WAIT_RESOLVED, True, False),
        (WorkChangeTransition.WAIT_DEADLINE_NOTICED, True, False),
    ],
)
def test_each_work_transition_keeps_the_wake_polarity_its_name_carried(
    transition: WorkChangeTransition,
    wakes_owner: bool,
    wakes_other: bool,
) -> None:
    line = WorkChangeLine(transition=transition, goal=_GOAL, owner_context_id=_OWNER)

    assert line_addresses_context(line, _OWNER) is True
    assert line_addresses_context(line, _OTHER) is False
    assert line_wakes_context(line, _OWNER) is wakes_owner
    assert line_wakes_context(line, _OTHER) is wakes_other


def test_an_addressed_plugin_line_reaches_only_its_context() -> None:
    line = PluginChangeLine(
        plugin=PluginName("im"),
        scope=PluginChangeScope.TASK,
        context_id=_OWNER,
    )

    assert line_addresses_context(line, _OWNER) is True
    assert line_addresses_context(line, _OTHER) is False
    assert line_wakes_context(line, _OWNER) is False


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


def test_every_line_kind_is_projected_and_named_by_its_own_kind() -> None:
    lines: tuple[ContextChangeLine, ...] = (
        ContextMetadataChangeLine(),
        ContextMetadataChangeLine(),
        PluginChangeLine(plugin=PluginName("web"), scope=PluginChangeScope.JOB),
    )

    projected = [
        ContextChangedProjection.model_validate(
            ContextChangedPresentation()(
                _message(
                    CONTEXT_CHANGED,
                    ContextChanged(lines=(line,)),
                    message_id=f"change-{index}",
                ),
                AgentViewContext(),
            ).data
        ).lines[0]
        for index, line in enumerate(lines)
    ]
    projected.append(
        ContextChangedProjection.model_validate(
            ContextChangedPresentation()(
                _message(
                    CONTEXT_CHANGED,
                    ContextChanged(
                        lines=(
                            WorkChangeLine(
                                transition=WorkChangeTransition.STARTED,
                                goal=_GOAL,
                                owner_context_id=_OWNER,
                            ),
                        )
                    ),
                    message_id="change-work",
                ),
                AgentViewContext(),
            ).data
        ).lines[0]
    )

    assert tuple(entry.change for entry in projected) == (
        *(line.kind for line in lines),
        ContextChangeKind.WORK,
    )
    assert set(ContextChangeKind) == {entry.change for entry in projected}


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
                    phase=WorkPhase.READY,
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
                goal=_GOAL,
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


def _delivered(state: ContextState, lines: tuple[ContextChangeLine, ...]) -> bool:
    message = _message(
        CONTEXT_CHANGED, ContextChanged(lines=lines), message_id="change-1"
    )
    definitions = context_message_registry()
    definition = definitions.resolve_current(CONTEXT_CHANGED)
    return message_is_inbox_eligible(
        state, state.runs[-1], definition.schema_version, message, definitions
    )


_START_UP_LINES = (
    ContextMetadataChangeLine(),
    PluginChangeLine(plugin=PluginName("report-writer"), scope=PluginChangeScope.JOB),
)


def test_a_line_before_the_runs_first_step_is_ineligible() -> None:
    assert _delivered(_context_state(with_step=False), _START_UP_LINES) is False


def test_the_same_line_after_the_runs_first_step_is_eligible() -> None:
    assert _delivered(_context_state(with_step=True), _START_UP_LINES) is True


def test_a_continuation_receives_changes_before_its_first_step() -> None:
    started = _context_state(with_step=True)
    settled = validated_conversation_state(
        started,
        {
            "runs": (started.runs[0].model_copy(update={"phase": RunPhase.WAITING}),),
            "steps": (
                started.steps[0].model_copy(
                    update={
                        "terminal": StepTerminal(
                            kind=StepTerminalKind.COMPLETED,
                            output=StepOutput(value=None),
                            error=None,
                        ),
                        "terminal_message_id": MessageId("step-ended"),
                        "terminal_at": OccurredAt(3),
                    }
                ),
            ),
        },
    )
    lineage = ContextLineage(nodes=(settled.record,))
    continued = admit_run(
        settled,
        RunInvocation(
            context_id=_OWNER,
            run_id=RunId("continuation"),
            operation_id=OperationId("continue"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(settled),
        system_recovery_ceiling=3,
    )

    assert (
        _delivered(
            continued,
            (
                WorkChangeLine(
                    transition=WorkChangeTransition.WAIT_RESOLVED,
                    goal=_GOAL,
                    owner_context_id=_OWNER,
                ),
            ),
        )
        is True
    )
