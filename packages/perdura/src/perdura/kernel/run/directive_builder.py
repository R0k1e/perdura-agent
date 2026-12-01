"""Prepare exact committed Run Steps through the canonical Agent Transform pipeline."""

from __future__ import annotations

from collections.abc import Awaitable
from functools import partial
from typing import Protocol

from anyio.to_thread import run_sync
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TranscriptPresentation,
)
from perdura.abi.notice.message_transform import AgentViewContext, AgentVisibleMessage
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.agent.notice.agent_context_assembler import assemble_agent_context
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_call_result import call_result_step
from perdura.kernel.execution.agent_projection import (
    delivery_model_disclosure_bindings,
    im_activation_user_action_bindings,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
)
from perdura.kernel.execution.agent_prompt_segments import (
    AgentGenerationTurn,
    RetainedDefinitionSegment,
)
from perdura.kernel.execution.code_history_compaction import CompactionTarget
from perdura.kernel.execution.code_history_state import code_history_compactable_source
from perdura.kernel.execution.compactable_prefix import build_compaction_request
from perdura.kernel.execution.directives import ExecuteCommittedStep
from perdura.kernel.execution.step_visible_messages import (
    recorded_step_visible_messages,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.answered_call import answered_call_for_step
from perdura.kernel.run.invocation_boundary import invocation_boundary
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.transcript import (
    prompt_generation_turns,
    retained_turns_compactable_source,
    run_generation_turns,
)
from perdura.primitive.identities import MessageId, StepId


class RunStepProjection(Protocol):
    @property
    def guide_registry(self) -> MessageGuideContributionRegistry: ...
    def definition(
        self, *, state: ContextState, step: StepProjection
    ) -> AgentDefinition: ...
    def context(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: ExecutionSettings,
    ) -> AgentViewContext: ...
    def data_plane(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: ExecutionSettings,
    ) -> Awaitable[tuple[AgentDataPlane, DashboardAssemblyFacts]]: ...
    def excluded_guide_owners(
        self, *, state: ContextState, step: StepProjection
    ) -> frozenset[str]: ...
    def recall_message_memory(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        messages: tuple[AgentVisibleMessage, ...],
    ) -> Awaitable[tuple[AgentVisibleMessage, ...]]: ...


class RetainedFrontForStep(Protocol):
    def __call__(
        self, *, state: ContextState, step_id: StepId
    ) -> Awaitable[RetainedDefinitionSegment | None]: ...


async def _with_retained_front(
    turns: tuple[AgentGenerationTurn, ...],
    *,
    window: RetainedTurnWindow,
    state: ContextState,
    retained_front: RetainedFrontForStep,
) -> tuple[AgentGenerationTurn, ...]:
    retained = window.retain(turns)
    if not retained:
        return turns
    floor = retained[0]
    front = await retained_front(state=state, step_id=floor.step_id)
    return (
        turns
        if front is None
        else tuple(
            turn.model_copy(update={"definition": front})
            if turn.step_id == floor.step_id
            else turn
            for turn in turns
        )
    )


async def prepare_step(
    state: ContextState,
    step: StepProjection,
    *,
    message_definitions: EffectiveMessageDefinitionRegistry,
    projection: RunStepProjection,
    filesystem: ContextFilesystemProjection,
    retained_front: RetainedFrontForStep,
    transcript_presentation: TranscriptPresentation = (
        TranscriptPresentation.STATE_PROJECTING
    ),
) -> ExecuteCommittedStep:
    run = state.run(step.run_id)
    if step.context_id != state.record.context_id or (
        filesystem.context_id,
        filesystem.run_id,
    ) != (step.context_id, step.run_id):
        raise ValueError("Committed Step requires its exact Context and Run filesystem")
    if (
        run.phase not in {RunPhase.RUNNING, RunPhase.PAUSING}
        or run.attempt != step.attempt
        or step.terminal is not None
    ):
        raise ValueError("Committed Step does not belong to the executing Run attempt")
    if run.started_at is None:
        raise ValueError("Executing Run requires its canonical first start time")
    settings = run.configuration.settings
    agent_definition = await run_sync(
        partial(projection.definition, state=state, step=step)
    )
    plane, dashboard_assembly = await projection.data_plane(
        state=state,
        step=step,
        filesystem=filesystem,
        settings=settings,
    )
    history = state.conversation.code_history
    _require_prior_steps_ended(state, step)
    recorded_prompt = state.step_prompts.get(step.step_id)
    # A new Step always replays its call and uses the run's presentation.
    # A recorded Step keeps the form it was sent with, including the
    # presentation recorded on that prompt.
    window_policy = _step_window_policy(
        step,
        replay_retained_calls=(
            True if recorded_prompt is None else recorded_prompt.replay_retained_calls
        ),
        transcript_presentation=(
            transcript_presentation
            if recorded_prompt is None
            else recorded_prompt.transcript_presentation
        ),
    )
    window = window_policy.retained_turn_window()
    prior_turns = await _with_retained_front(
        prompt_generation_turns(
            state,
            before_seq=step.seq,
            window=window,
            history=history,
        ),
        window=window,
        state=state,
        retained_front=retained_front,
    )
    call_step = (
        call_result_step(window_policy, prior_turns=prior_turns, step_index=step.seq)
        if step.mode is StepMode.NORMAL
        else None
    )
    call_result = None
    recording = recorded_step_visible_messages(
        state.operations,
        state.step_prompts,
        step.step_id,
    )
    if recording.visible_messages is not None:
        # A Step whose decision is already committed reuses its recorded
        # pure-data projection instead of re-running the Transform, so
        # projection evolution or retirement cannot break it.
        agent_context = AgentContext(
            definition=agent_definition,
            data_plane=plane,
            visible_messages=recording.visible_messages,
        )
    else:
        # Only an unrecorded Step transforms its committed inbox for the first time.
        _require_unique_ids(
            step.inbox_message_ids,
            location=f"step[{step.step_id}].inbox_message_ids",
        )
        frames = state.inbox.framed_messages(
            run_id=step.run_id,
            step_id=step.step_id,
            message_ids=step.inbox_message_ids,
            definitions=message_definitions,
        )
        context = await run_sync(
            partial(
                projection.context,
                state=state,
                step=step,
                filesystem=filesystem,
                settings=settings,
            )
        )
        disclosed_context = context.model_copy(
            update={
                "delivery_model_disclosures": delivery_model_disclosure_bindings(
                    state, tuple(message for _version, message in frames)
                ),
                "im_activation_user_actions": im_activation_user_action_bindings(
                    state, tuple(message for _version, message in frames)
                ),
            }
        )
        assembled_context = await run_sync(
            assemble_agent_context,
            agent_definition,
            plane,
            frames,
            message_definitions,
            projection.guide_registry,
            disclosed_context,
            projection.excluded_guide_owners(state=state, step=step),
        )
        # An ordinary transcript does not receive implicit memory hits. A
        # result the model asks for still arrives as that call's observation.
        if transcript_presentation is TranscriptPresentation.ORDINARY_TRANSCRIPT:
            recalled_visible_messages = assembled_context.visible_messages
        else:
            recalled_visible_messages = await projection.recall_message_memory(
                state=state,
                step=step,
                messages=assembled_context.visible_messages,
            )
        if call_step is not None:
            answered = answered_call_for_step(
                state,
                step,
                call_step=call_step,
                visible_messages=recalled_visible_messages,
            )
            if answered is not None:
                recalled_visible_messages, call_result = answered
        agent_context = assembled_context.model_copy(
            update={"visible_messages": recalled_visible_messages}
        )
    full_required = None
    compaction = None
    if step.mode is StepMode.COMPRESSION:
        plan = step.code_history_compaction
        if plan is None:
            raise ValueError("A compression Step requires its committed plan")
        compaction = build_compaction_request(
            code_history_compactable_source(history)
            if plan.mode.target is CompactionTarget.CODE_HISTORY
            else retained_turns_compactable_source(
                run_generation_turns(
                    state,
                    prior_steps=state.prior_history_steps(before_seq=step.seq),
                    history=history,
                ),
                history=history,
                replays_calls=window_policy.replay_retained_calls,
            ),
            plan=plan,
        )
    if compaction is not None:
        previous_steps = state.prior_history_steps(before_seq=step.seq)
        if previous_steps:
            previous = previous_steps[-1]
            if (
                previous.mode is StepMode.COMPRESSION
                and previous.terminal is not None
                and previous.terminal.error is not None
            ):
                compaction = compaction.model_copy(
                    update={"previous_failure": previous.terminal.error.agent_sentence}
                )
    if step.mode is StepMode.COMPRESSION and compaction is None:
        raise ValueError(
            "prepare_step: context-compaction Step has no "
            f"eligible source; step_id={step.step_id!r}"
        )
    return ExecuteCommittedStep(
        run=run,
        goal_signature=state.record.goal_signature,
        attempt=step.attempt,
        step_id=step.step_id,
        step_index=step.seq,
        step_started_message_id=step.started_message_id,
        agent_context=agent_context,
        settings=settings,
        prior_turns=prior_turns,
        window_policy=window_policy,
        mode=step.mode,
        code_history_compaction=compaction,
        dashboard_assembly=dashboard_assembly,
        occurred_at=step.started_at,
        full_required=full_required,
        call_result=call_result,
        invocation=invocation_boundary(state, step, run),
    )


def _step_window_policy(
    step: StepProjection,
    *,
    replay_retained_calls: bool,
    transcript_presentation: TranscriptPresentation,
) -> AgentPromptWindowPolicy:
    """The Step's own recorded window, carried verbatim (PROMPT-TAIL-005).

    render_agent_prompt retains turns by this value rather than by any
    executor-level policy built from current settings, which is what let a
    narrowed Step's two readers of the window disagree
    (the divergence this package closes); `for_recorded_window` states how
    that window becomes a policy. `replay_retained_calls` is true for a
    new Step and the recorded value for a Step whose prompt already exists,
    so Full Context re-renders what was sent.
    """

    window = step.retained_turn_window
    if window is None:
        raise ValueError(
            "prepare_step: committed Step has no recorded "
            f"retained-turn window; step_id={step.step_id!r}"
        )
    return AgentPromptWindowPolicy.for_recorded_window(
        window,
        replay_retained_calls=replay_retained_calls,
        transcript_presentation=transcript_presentation,
    )


def _require_prior_steps_ended(
    state: ContextState,
    current_step: StepProjection,
) -> None:
    if state.active_step_ids() != frozenset({current_step.step_id}):
        raise ValueError("A prior conversation Step has no committed terminal result")


def _require_unique_ids(
    message_ids: tuple[MessageId, ...],
    *,
    location: str,
) -> None:
    if len(message_ids) == len(set(message_ids)):
        return
    raise ValueError(
        "prepare_step: duplicate MessageId; "
        f"location={location} message_ids={message_ids!r}"
    )


__all__ = [
    "prepare_step",
]
