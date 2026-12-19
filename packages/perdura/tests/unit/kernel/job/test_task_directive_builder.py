"""Native Run-boundary coverage for preparing one committed Step.

The former Task builder scanned append receipts, skipped Task phases, and could
emit several directives from one batch. Those were Task-owned batch mechanics
and have no Run-boundary equivalent: ``ContextRunLoop._dispatch`` selects one
active Run Step and calls ``prepare_step`` for that exact Step. Task start-time
diagnostics, ``known_task_ids`` errors, and ``context.refresh`` are likewise
retired inputs. The supported one-Step identity, inbox, transcript, and prompt
contracts remain asserted below.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.step_prompts import recorded_step_prompt
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    SyscallResult,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMemoryHit,
    AgentVisibleMessageMeta,
    AgentVisibleMessageProjection,
    MessagePresentation,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    WakeAlways,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.state import ContextState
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
    RetainedDefinitionSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    ErrorCategory,
    StepError,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepExecutionEvidence,
    StepFailureOrigin,
    StepInterruptionEvidence,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.directive_builder import prepare_step
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
)
from pydantic import BaseModel, ConfigDict

_MESSAGE_NAME = parse_message_name("test.directive_mailbox")
_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    wake=WakeAlways(),
)


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


class _Transform:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[MessageId] = []
        self.fail = fail

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        self.calls.append(message.meta.id)
        if self.fail:
            raise AssertionError("recorded visible messages must bypass Transform")
        return AgentVisibleMessageProjection(data=message.data)


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _definitions(transform: _Transform) -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    registry.register(
        MessageDefinition(
            name=_MESSAGE_NAME,
            scope=MessageScope.CONTEXT,
            payload=_Payload,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    registry.register_presentation(
        _MESSAGE_NAME,
        MessagePresentation(projector=transform),
        owner="directive-test",
        visibility=_VISIBILITY,
    )
    registry.close()
    effective, _installer = compose_effective_message_definition_registry(registry)
    return effective


def _message(message_id: MessageId) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=_MESSAGE_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:prepare-step"),
            ),
            at=OccurredAt(1.0),
        ),
        data=_Payload(text=str(message_id)),
    )


def _visible_message(message_id: MessageId) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=message_id,
            name=_MESSAGE_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:recorded"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"text": str(message_id)},
    )


class _Projection:
    def __init__(
        self,
        *,
        recall: Callable[
            [tuple[AgentVisibleMessage, ...]], tuple[AgentVisibleMessage, ...]
        ]
        | None = None,
        fail_on_context: bool = False,
        fail_on_recall: bool = False,
    ) -> None:
        self.guide_registry = MessageGuideContributionRegistry()
        self.context_calls = 0
        self.recall_inputs: list[tuple[AgentVisibleMessage, ...]] = []
        self._recall = recall
        self._fail_on_context = fail_on_context
        self._fail_on_recall = fail_on_recall

    def definition(
        self, *, state: ContextState, step: StepProjection
    ) -> AgentDefinition:
        del state, step
        return AgentDefinition(base_instructions=("Execute the committed Step.",))

    def context(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: object,
    ) -> AgentViewContext:
        del state, step, filesystem, settings
        self.context_calls += 1
        if self._fail_on_context:
            raise AssertionError("recorded visible messages must bypass assembly")
        return AgentViewContext()

    async def data_plane(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: object,
    ) -> tuple[AgentDataPlane, DashboardAssemblyFacts]:
        del step, filesystem, settings
        return (
            AgentDataPlane(
                context=AgentDataPlaneContext(
                    context_id=state.record.context_id,
                    instructions=state.record.instructions,
                ),
                skills=(),
                timezone_policy=TimezonePolicy(),
            ),
            DashboardAssemblyFacts(
                work_items=(),
                skills=(),
                instruction_files=(),
                code_history=CodeHistoryState(),
            ),
        )

    def excluded_guide_owners(
        self, *, state: ContextState, step: StepProjection
    ) -> frozenset[str]:
        del state, step
        return frozenset()

    async def recall_message_memory(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        messages: tuple[AgentVisibleMessage, ...],
    ) -> tuple[AgentVisibleMessage, ...]:
        del state, step
        self.recall_inputs.append(messages)
        if self._fail_on_recall:
            raise AssertionError("recorded visible messages must bypass recall")
        return messages if self._recall is None else self._recall(messages)


async def _no_retained_front(*, state: ContextState, step_id: StepId) -> None:
    del state, step_id
    return None


def _filesystem(
    state: ContextState,
    step: StepProjection,
    *,
    context_id: ContextId | None = None,
    run_id: RunId | None = None,
) -> ContextFilesystemProjection:
    root = Path("/test/context")
    return ContextFilesystemProjection(
        workspace_namespace=FilesystemNamespace.TASK,
        user_namespace=FilesystemNamespace.TASK,
        workspace_owner_context_id=state.record.context_id
        if context_id is None
        else context_id,
        user_owner_context_id=state.record.context_id
        if context_id is None
        else context_id,
        context_id=state.record.context_id if context_id is None else context_id,
        run_id=step.run_id if run_id is None else run_id,
        workdir=root / "workspace",
        workspace_access=FileAccess.READ_WRITE,
        shared_root=root / "shared",
        user_root=root / "workspace",
    )


def _base(
    *, steps: int = 1, recorded: bool = False
) -> tuple[ContextState, StepProjection]:
    state = long_context(
        runs=1,
        steps_per_run=steps,
        messages_per_run=0,
    ).state
    run = state.runs[-1]
    active = state.step(run.step_ids[-1]).model_copy(
        update={"inbox_message_ids": (), "wake_message_ids": ()}
    )
    state = _replace_step(state, active)
    if not recorded:
        state = _without_decision_and_prompt(state, active.step_id)
    return state, active


def _replace_step(state: ContextState, step: StepProjection) -> ContextState:
    steps = tuple(
        step if candidate.step_id == step.step_id else candidate
        for candidate in state.steps
    )
    return state.model_copy(update={"steps": steps})


def _with_inbox(
    state: ContextState,
    step: StepProjection,
    message_ids: tuple[MessageId, ...],
) -> tuple[ContextState, StepProjection]:
    updated_step = step.model_copy(
        update={"inbox_message_ids": message_ids, "wake_message_ids": message_ids}
    )
    frames = tuple(
        RunInboxFrame(
            message_id=message_id,
            schema_version=SchemaVersion(1),
            meta=_message(message_id).meta,
            payload={"text": str(message_id)},
        )
        for message_id in message_ids
    )
    deliveries = tuple(
        RunInboxDelivery(
            run_id=step.run_id,
            message_id=message_id,
            position=LogPosition(index + 4),
            phase=RunInboxDeliveryPhase.RESERVED,
            reserved_by_step_id=step.step_id,
        )
        for index, message_id in enumerate(message_ids)
    )
    updated_state = _replace_step(state, updated_step).model_copy(
        update={"inbox": RunInboxState(frames=frames, deliveries=deliveries)}
    )
    return updated_state, updated_step


def _snapshot(
    step: StepProjection,
    visible: tuple[AgentVisibleMessage, ...],
) -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content="test system prompt",
        context_prefix=ContextPrefix(sections=()),
        retained_turns=(),
        current_mailbox_content="[]",
        current_inbox_message_ids=step.inbox_message_ids,
        current_step_index=step.seq,
        timezone_policy=TimezonePolicy(),
        current_visible_messages=visible,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            step.retained_turn_window or RetainedTurnWindow.unbounded(),
            replay_retained_calls=True,
        ),
    )


def _record_prompt(
    state: ContextState,
    step: StepProjection,
    visible: tuple[AgentVisibleMessage, ...],
) -> ContextState:
    remaining = tuple(
        record
        for record in state.step_prompts.records
        if record.step_id != step.step_id
    )
    state = state.model_copy(
        update={"step_prompts": StepPromptState(records=remaining)}
    )
    return recorded_step_prompt(
        state,
        step_id=step.step_id,
        snapshot=_snapshot(step, visible),
    )


def _without_decision_and_prompt(state: ContextState, step_id: StepId) -> ContextState:
    decision = state.operations.decision_of(step_id)
    operations = state.operations.operations
    if decision is not None:
        operations = tuple(
            operation
            for operation in operations
            if operation.operation_id != decision.operation_id
        )
    return state.model_copy(
        update={
            "operations": OperationState(operations=operations),
            "step_prompts": StepPromptState(
                records=tuple(
                    record
                    for record in state.step_prompts.records
                    if record.step_id != step_id
                )
            ),
        }
    )


async def _prepare(
    state: ContextState,
    step: StepProjection,
    *,
    transform: _Transform | None = None,
    projection: _Projection | None = None,
    filesystem: ContextFilesystemProjection | None = None,
):
    selected_transform = transform or _Transform()
    selected_projection = projection or _Projection()
    return await prepare_step(
        state,
        step,
        message_definitions=_definitions(selected_transform),
        projection=selected_projection,
        filesystem=(_filesystem(state, step) if filesystem is None else filesystem),
        retained_front=_no_retained_front,
    )


@pytest.mark.anyio
async def test_prepare_step_preserves_exact_run_step_and_recorded_window() -> None:
    state, step = _base()
    window = RetainedTurnWindow.jumping(bound=4, ceiling=9, floor=2)
    step = step.model_copy(update={"retained_turn_window": window})
    state = _replace_step(state, step)
    state = _without_decision_and_prompt(state, step.step_id)

    directive = await _prepare(state, step)

    run = state.run(step.run_id)
    assert directive.run == run
    assert directive.attempt == run.attempt == step.attempt
    assert directive.step_id == step.step_id
    assert directive.step_index == step.seq
    assert directive.step_started_message_id == step.started_message_id
    assert directive.occurred_at == step.started_at
    assert directive.settings == run.configuration.settings
    assert directive.window_policy.retained_turn_window() == window
    assert directive.window_policy.replay_retained_calls is True
    assert directive.full_required is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "window",
    [
        RetainedTurnWindow.bounded(1),
        RetainedTurnWindow.jumping(bound=1, ceiling=1, floor=2),
        RetainedTurnWindow.bounded(0),
        RetainedTurnWindow.jumping(bound=1, ceiling=1, floor=4),
    ],
)
async def test_prepare_step_resolves_the_selected_floor_and_keeps_the_jump_sentinel(
    window: RetainedTurnWindow,
) -> None:
    state, step = _base(steps=4)
    step = step.model_copy(update={"retained_turn_window": window})
    state = _replace_step(state, step)
    resolved: list[StepId] = []

    async def recorded_front(
        *, state: ContextState, step_id: StepId
    ) -> RetainedDefinitionSegment:
        resolved.append(step_id)
        record = state.step_prompts.get(step_id)
        assert record is not None
        front = state.prompt_definitions.get(record.definition_digest)
        assert front is not None
        return front

    directive = await prepare_step(
        state,
        step,
        message_definitions=_definitions(_Transform()),
        projection=_Projection(),
        filesystem=_filesystem(state, step),
        retained_front=recorded_front,
    )

    sentinel = directive.prior_turns[0]
    assert sentinel.step_index == 0
    assert sentinel.definition is None
    retained = window.retain(directive.prior_turns)
    if retained:
        floor = retained[0]
        assert floor.step_index == 2
        assert resolved == [floor.step_id]
        record = state.step_prompts.get(floor.step_id)
        assert record is not None
        assert floor.definition == state.prompt_definitions.get(
            record.definition_digest
        )
    else:
        assert resolved == []


@pytest.mark.anyio
async def test_prepare_step_rejects_a_foreign_context_or_filesystem() -> None:
    state, step = _base()
    foreign_step = step.model_copy(update={"context_id": ContextId("foreign")})
    with pytest.raises(ValueError, match="exact Context and Run filesystem"):
        await _prepare(state, foreign_step)

    foreign_filesystem = _filesystem(
        state,
        step,
        context_id=ContextId("foreign"),
    )
    with pytest.raises(ValueError, match="exact Context and Run filesystem"):
        await _prepare(state, step, filesystem=foreign_filesystem)

    foreign_run_filesystem = _filesystem(state, step, run_id=RunId("foreign"))
    with pytest.raises(ValueError, match="exact Context and Run filesystem"):
        await _prepare(state, step, filesystem=foreign_run_filesystem)


@pytest.mark.anyio
async def test_pausing_run_remains_an_executable_committed_attempt() -> None:
    state, step = _base()
    state = state.model_copy(
        update={
            "runs": (
                state.runs[0].model_copy(
                    update={"phase": RunPhase.PAUSING, "pause_requested": True}
                ),
            )
        }
    )

    directive = await _prepare(state, step)

    assert directive.run.phase is RunPhase.PAUSING


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "expected"),
    (
        ("paused_run", "executing Run attempt"),
        ("stale_attempt", "executing Run attempt"),
        ("terminal_step", "executing Run attempt"),
        ("missing_start", "canonical first start time"),
    ),
)
async def test_prepare_step_rejects_non_active_run_step_facts(
    case: str, expected: str
) -> None:
    state, step = _base()
    if case == "paused_run":
        state = state.model_copy(
            update={
                "runs": (state.runs[0].model_copy(update={"phase": RunPhase.PAUSED}),)
            }
        )
    elif case == "stale_attempt":
        step = step.model_copy(update={"attempt": AttemptOrdinal(2)})
    elif case == "terminal_step":
        step = step.model_copy(
            update={
                "terminal_message_id": MessageId("already-terminal"),
                "terminal_at": OccurredAt(9.0),
                "terminal": StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=None),
                    error=None,
                ),
            }
        )
    elif case == "missing_start":
        state = state.model_copy(
            update={"runs": (state.runs[0].model_copy(update={"started_at": None}),)}
        )
    with pytest.raises(ValueError, match=expected):
        await _prepare(state, step)


@pytest.mark.anyio
async def test_prepare_step_rejects_an_absent_run_and_an_unended_prior_step() -> None:
    state, step = _base(steps=2)
    with pytest.raises(ValueError, match="Run is absent"):
        await _prepare(state, step.model_copy(update={"run_id": RunId("missing")}))

    prior = state.steps[0].model_copy(
        update={
            "execution": None,
            "terminal_message_id": None,
            "terminal_at": None,
            "terminal": None,
        }
    )
    state = _replace_step(state, prior)
    with pytest.raises(
        ValueError, match="prior conversation Step has no committed terminal"
    ):
        await _prepare(state, step)


@pytest.mark.anyio
async def test_step_inbox_order_is_exact_and_repeated_preparation_is_stable() -> None:
    state, step = _base()
    ids = (MessageId("inbox-second"), MessageId("inbox-first"))
    state, step = _with_inbox(state, step, ids)
    state = _without_decision_and_prompt(state, step.step_id)
    transform = _Transform()

    first = await _prepare(state, step, transform=transform)
    repeated = await _prepare(state, step, transform=transform)

    assert tuple(item.message_id for item in state.inbox.deliveries) == ids
    assert tuple(item.phase for item in state.inbox.deliveries) == (
        RunInboxDeliveryPhase.RESERVED,
        RunInboxDeliveryPhase.RESERVED,
    )
    assert tuple(item.reserved_by_step_id for item in state.inbox.deliveries) == (
        step.step_id,
        step.step_id,
    )
    assert first == repeated
    assert first.step_id == step.step_id
    assert (
        tuple(
            message.meta.message_id for message in first.agent_context.visible_messages
        )
        == ids
    )


@pytest.mark.anyio
async def test_duplicate_step_inbox_ids_fail_before_any_projection() -> None:
    state, step = _base()
    duplicate = MessageId("same-message")
    step = step.model_copy(update={"inbox_message_ids": (duplicate, duplicate)})
    state = _replace_step(state, step)
    transform = _Transform()
    projection = _Projection()

    with pytest.raises(ValueError, match="duplicate MessageId"):
        await _prepare(state, step, transform=transform, projection=projection)
    assert projection.context_calls == 0


@pytest.mark.anyio
async def test_missing_run_inbox_delivery_fails_closed() -> None:
    state, step = _base()
    step = step.model_copy(update={"inbox_message_ids": (MessageId("missing"),)})
    state = _replace_step(state, step)
    state = _without_decision_and_prompt(state, step.step_id)

    with pytest.raises(ValueError, match="delivery does not exist"):
        await _prepare(state, step)


def test_run_inbox_frame_rejects_a_foreign_message_identity() -> None:
    message = _message(MessageId("canonical"))
    with pytest.raises(ValueError, match="Message identity mismatch"):
        RunInboxFrame(
            message_id=MessageId("expected"),
            schema_version=SchemaVersion(1),
            meta=message.meta,
            payload={"text": "expected"},
        )


@pytest.mark.anyio
async def test_prior_run_transcript_is_separate_from_current_mailbox() -> None:
    state, current = _base(steps=2)
    prior = state.steps[0]
    current = current.model_copy(update={"inbox_message_ids": (MessageId("now"),)})
    state, current = _with_inbox(state, current, current.inbox_message_ids)
    state = _without_decision_and_prompt(state, current.step_id)

    directive = await _prepare(state, current)

    assert tuple(turn.step_id for turn in directive.prior_turns) == (prior.step_id,)
    assert tuple(
        message.meta.message_id for message in directive.agent_context.visible_messages
    ) == (MessageId("now"),)


def _interrupted(
    step: StepProjection,
    *,
    disposition: InterruptedInboxDisposition,
    code_began: bool,
) -> StepProjection:
    execution_result = (
        None if step.execution is None else step.execution.execution_result
    )
    return step.model_copy(
        update={
            "terminal_message_id": MessageId(f"{step.step_id}:interrupted"),
            "terminal_at": OccurredAt(500.0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(
                        summary="Runtime restarted while the Step was active."
                    ),
                    agent_sentence="Runtime restarted while the Step was active.",
                    location="test:interrupted-step",
                ),
                execution_result=execution_result,
                failure_origin=StepFailureOrigin.RUNTIME_INTERRUPTED,
                interruption=StepInterruptionEvidence(
                    recovered_by=RuntimeComponentId("test:recovery"),
                    execution=StepExecutionEvidence(
                        code_began=code_began,
                        outcome_unknown_operation_ids=(),
                    ),
                    inbox_disposition=disposition,
                ),
            ),
        }
    )


def _without_prior_decision(state: ContextState, prior: StepProjection) -> ContextState:
    return _without_decision_and_prompt(state, prior.step_id)


def _without_prompt(state: ContextState, step_id: StepId) -> ContextState:
    return state.model_copy(
        update={
            "step_prompts": StepPromptState(
                records=tuple(
                    record
                    for record in state.step_prompts.records
                    if record.step_id != step_id
                )
            )
        }
    )


@pytest.mark.anyio
async def test_prior_step_without_recorded_inference_contributes_no_turn() -> None:
    state, current = _base(steps=2)
    prior = state.steps[0]
    state = _without_prior_decision(state, prior)

    directive = await _prepare(state, current)

    assert directive.prior_turns == ()


@pytest.mark.anyio
async def test_committed_prior_decision_without_prompt_contributes_no_turn() -> None:
    state, current = _base(steps=2)
    prior = state.steps[0]
    state = _without_prompt(state, prior.step_id)

    directive = await _prepare(state, current)

    assert state.operations.decision_of(prior.step_id) is not None
    assert directive.prior_turns == ()


@pytest.mark.anyio
async def test_malformed_committed_completion_fails_as_native_run_transcript() -> None:
    state, current = _base(steps=2)
    prior = state.steps[0]
    decision = state.operations.decision_of(prior.step_id)
    assert decision is not None
    invalid = decision.model_copy(
        update={"result": SyscallResult(value={"content": "incomplete"})}
    )
    state = state.model_copy(
        update={
            "operations": OperationState(
                operations=tuple(
                    invalid if item.operation_id == decision.operation_id else item
                    for item in state.operations.operations
                )
            )
        }
    )

    with pytest.raises(ValueError, match="committed ModelCompletion is invalid"):
        await _prepare(state, current)


@pytest.mark.anyio
async def test_succeeded_but_requeued_decision_contributes_no_turn() -> None:
    state, current = _base(steps=2)
    prior = _interrupted(
        state.steps[0],
        disposition=InterruptedInboxDisposition.REQUEUED,
        code_began=False,
    )
    state = _replace_step(state, prior)

    directive = await _prepare(state, current)

    assert state.operations.decision_of(prior.step_id) is not None
    assert directive.prior_turns == ()


@pytest.mark.anyio
async def test_requeued_interruption_without_decision_contributes_no_turn() -> None:
    state, current = _base(steps=2)
    prior = _interrupted(
        state.steps[0],
        disposition=InterruptedInboxDisposition.REQUEUED,
        code_began=False,
    )
    state = _replace_step(state, prior)
    state = _without_prior_decision(state, prior)

    directive = await _prepare(state, current)

    assert directive.prior_turns == ()


@pytest.mark.anyio
async def test_interrupted_step_retained_as_prior_work_keeps_its_turn() -> None:
    state, current = _base(steps=2)
    prior = _interrupted(
        state.steps[0],
        disposition=InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN,
        code_began=True,
    )
    state = _replace_step(state, prior)

    directive = await _prepare(state, current)

    assert tuple(turn.step_id for turn in directive.prior_turns) == (prior.step_id,)


@pytest.mark.anyio
async def test_maintenance_without_inference_contributes_no_turn() -> None:
    state, current = _base(steps=2)
    prior = state.steps[0].model_copy(update={"mode": StepMode.MAINTENANCE})
    state = _replace_step(state, prior)
    state = _without_prior_decision(state, prior)

    directive = await _prepare(state, current)

    assert directive.prior_turns == ()


@pytest.mark.anyio
async def test_maintenance_with_inference_contributes_its_turn() -> None:
    state, current = _base(steps=2)
    prior = state.steps[0].model_copy(update={"mode": StepMode.MAINTENANCE})
    state = _replace_step(state, prior)

    directive = await _prepare(state, current)

    assert tuple(turn.step_id for turn in directive.prior_turns) == (prior.step_id,)


@pytest.mark.anyio
@pytest.mark.parametrize("prior_mode", [StepMode.MAINTENANCE, StepMode.COMPRESSION])
async def test_full_state_is_not_forced_after_prior_maintenance_or_compression(
    prior_mode: StepMode,
) -> None:
    state, current = _base(steps=2)
    prior = state.steps[0].model_copy(update={"mode": prior_mode})
    state = _replace_step(state, prior)

    directive = await _prepare(state, current)

    assert directive.full_required is None
    assert directive.step_id == current.step_id


@pytest.mark.anyio
async def test_recorded_visible_mailbox_reuses_projection_without_transform_or_recall() -> (
    None
):
    state, step = _base(recorded=True)
    state, step = _with_inbox(state, step, (MessageId("recorded-message"),))
    mailbox = (_visible_message(MessageId("recorded-message")),)
    state = _record_prompt(state, step, mailbox)
    transform = _Transform(fail=True)
    projection = _Projection(fail_on_context=True, fail_on_recall=True)

    directive = await _prepare(
        state,
        step,
        transform=transform,
        projection=projection,
    )

    assert directive.agent_context.visible_messages == mailbox
    assert projection.context_calls == 0
    assert projection.recall_inputs == []


@pytest.mark.anyio
async def test_recorded_decision_without_visible_mailbox_is_refused() -> None:
    state, step = _base(recorded=True)
    ids = (MessageId("frozen-2"), MessageId("frozen-1"))
    state, step = _with_inbox(state, step, ids)
    state = _record_prompt(state, step, ())
    prompt = state.step_prompts.get(step.step_id)
    assert prompt is not None
    invalid = prompt.model_copy(update={"visible_messages": None})
    state = state.model_copy(
        update={
            "step_prompts": state.step_prompts.model_copy(
                update={"records": (invalid,)}
            )
        }
    )
    transform = _Transform()
    projection = _Projection()

    with pytest.raises(ValueError, match="visible"):
        await _prepare(
            state,
            step,
            transform=transform,
            projection=projection,
        )
    assert projection.context_calls == 0
    assert projection.recall_inputs == []


@pytest.mark.anyio
async def test_fresh_step_recall_hits_remain_scoped_to_their_message() -> None:
    state, step = _base()
    ids = (MessageId("message-one"), MessageId("message-two"))
    state, step = _with_inbox(state, step, ids)
    state = _without_decision_and_prompt(state, step.step_id)
    hit = AgentVisibleMessageMemoryHit(
        context_id=LONG_CONTEXT_ID,
        path="memory/retry-guidance",
        title="Retry guidance",
        excerpt="Retry after checking the prior result.",
        score=0.9,
    )

    def recall(
        messages: tuple[AgentVisibleMessage, ...],
    ) -> tuple[AgentVisibleMessage, ...]:
        return tuple(
            message.model_copy(update={"memory": (hit,)})
            if message.meta.message_id == ids[1]
            else message
            for message in messages
        )

    projection = _Projection(recall=recall)
    directive = await _prepare(state, step, projection=projection)
    one, two = directive.agent_context.visible_messages

    assert one.meta.message_id == ids[0]
    assert one.memory == ()
    assert two.meta.message_id == ids[1]
    assert two.memory == (hit,)


@pytest.mark.anyio
async def test_context_state_json_round_trip_preserves_recorded_visible_mailbox() -> (
    None
):
    state, step = _base()
    mailbox = (_visible_message(MessageId("json-message")),)
    state = _record_prompt(state, step, mailbox)

    restored = ContextState.model_validate_json(state.model_dump_json())

    assert restored.step_prompts.get(step.step_id) is not None
    assert restored.step_prompts.get(step.step_id).recorded_visible_messages == mailbox


__all__ = []
