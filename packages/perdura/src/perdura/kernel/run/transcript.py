"""A Context's retained conversation, and the prefix of it a Run may compact.

The transcript is derived from committed Step facts rather than stored, so the
two readers that need it -- the directive builder, which sends it, and the
continuation builder, which decides whether it has outgrown the budget -- have
to agree exactly. They agree by reading it here.

A conversation that has already compacted its transcript keeps the summary and
the cursor in its lineage's `CodeHistoryState`; the turns at or before that cursor are
not assembled at all, which is what makes them unrecoverable to the Agent
rather than merely unrendered (RETRIEVAL-001).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.provider import ModelCompletion
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
)
from perdura.kernel.execution.agent_provider_message import replayed_call_text
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.execution.code_history_state import render_compacted_transcript
from perdura.kernel.execution.compactable_prefix import (
    CompactableSource,
    CompactableSourceEntry,
)
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.step_decision import executed_call
from perdura.kernel.execution.step_prompt_record import (
    StepPromptRecord,
    recorded_state_for_prompt,
)

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.execution.step_interruption import InterruptedInboxDisposition
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import StepSeq
from perdura.primitive.identity_span import (
    IncrementalStateDiverged,
    cross_check_incremental_state,
)
from pydantic import ValidationError

_TURN_PART_SEPARATOR = "\n"


def run_generation_turns(
    state: ContextState,
    *,
    prior_steps: tuple[StepProjection, ...],
    history: CodeHistoryState,
) -> tuple[AgentGenerationTurn, ...]:
    """The ordered turns this Task's next prompt may retain."""

    turns: list[AgentGenerationTurn] = []
    for step in prior_steps:
        if step.mode is StepMode.COMPRESSION and (
            step.terminal is None or step.terminal.kind is not StepTerminalKind.FAILED
        ):
            continue
        if _summarized_away(step, history):
            continue
        if _requeued_after_interruption(step):
            # Interrupted-Step recovery already decided this Step's code
            # never began: its
            # inbox was requeued rather than retained, which is exactly the
            # case of a decision that may have committed -- even succeeded --
            # without the Step's code ever running. Reading that already
            # published disposition, rather than re-deriving "code began"
            # here, keeps this skip from being a second authority.
            continue
        operation = state.operations.decision_of(step.step_id)
        if operation is None:
            # A prior terminal Step can legitimately have recorded no
            # inference -- e.g. its sandbox died before the decision request
            # committed and the runtime restarted the Task. It contributed no
            # turn, exactly like a recorded operation with no prompt record.
            continue
        prompt = state.step_prompts.get(step.step_id)
        if prompt is None:
            continue
        turns.append(_generation_turn(step, operation, prompt))
    return tuple(turns)


def _generation_turn(
    step: StepProjection,
    operation: OperationRecord,
    prompt: StepPromptRecord,
) -> AgentGenerationTurn:
    """One retained turn from a committed Step.

    A failed Compression Step's recorded mailbox is the compaction request.
    Later ordinary turns keep that Step's failure fact, its recorded call and
    its recorded state segment. The next Step diffs against the immediately
    previous turn's segment, so dropping the segment stops the run. The
    prompt record stays the complete audit copy.
    """

    completion = _recorded_completion(operation)
    state = recorded_state_for_prompt(prompt)
    if step.mode is StepMode.COMPRESSION:
        error = None if step.terminal is None else step.terminal.error
        return AgentGenerationTurn(
            step_id=step.step_id,
            step_index=step.seq,
            mailbox_content="" if error is None else error.agent_sentence,
            completion=completion,
            state=state,
            definition=None,
        )
    turn = prompt.turn
    return AgentGenerationTurn(
        step_id=step.step_id,
        step_index=step.seq,
        mailbox_content=turn.mailbox_content,
        mailbox_media=turn.mailbox_media,
        mailbox_segments=turn.mailbox_segments,
        observations_content=turn.observations_content,
        observations_media=turn.observations_media,
        observation_segments=turn.observation_segments,
        observation_is_call_result=turn.observation_is_call_result,
        completion=completion,
        state=state,
        # The static front is the same 157 KB value for every turn of
        # a cycle and is never written to state. Only the assembly
        # that renders a Provider request needs it, and only for the
        # floor turn, so it resolves it from that Step's own request
        # Message instead (`resolve_retained_front`).
        definition=None,
    )


def retained_generation_turns(
    state: ContextState,
    *,
    before_seq: StepSeq,
    windows: tuple[RetainedTurnWindow, ...],
    history: CodeHistoryState,
) -> tuple[AgentGenerationTurn, ...]:
    """The turns before `before_seq` that any of `windows` can retain.

    A jumping window retains only turns at or above its floor, and each turn
    is its own Step's, so only the Steps from the lowest floor on are read.
    Any other window may retain a turn of any Step. Applying a window to what
    this returns gives what applying it to every turn of the Task gives; with
    the incremental cross-check on, the two are compared.
    """

    floors = tuple(_floor(window) for window in windows)
    lowest = (
        None
        if not floors or any(floor is None for floor in floors)
        else min(floor for floor in floors if floor is not None)
    )
    turns = run_generation_turns(
        state,
        prior_steps=state.prior_history_steps(
            before_seq=before_seq,
            at_or_above=None if lowest is None else StepSeq(lowest),
        ),
        history=history,
    )
    if cross_check_incremental_state() and lowest is not None:
        whole = run_generation_turns(
            state,
            prior_steps=state.prior_history_steps(before_seq=before_seq),
            history=history,
        )
        if tuple(turn for turn in whole if int(turn.step_index) >= lowest) != turns:
            raise IncrementalStateDiverged(
                "retained_generation_turns: the turns from the lowest floor differ "
                f"from every turn at or above it; before_seq={int(before_seq)}"
            )
    return turns


def prompt_generation_turns(
    state: ContextState,
    *,
    before_seq: StepSeq,
    window: RetainedTurnWindow,
    history: CodeHistoryState,
) -> tuple[AgentGenerationTurn, ...]:
    """The turns one Step's prompt reads of its Task's transcript.

    A prompt retains what `window` retains, and compares its oldest retained
    turn with the oldest turn the Task has to tell whether its window jumped
    (`mailbox_window_jumped`); no other turn reaches it. So this is the oldest
    turn followed by every turn `window` can retain, which is every turn
    whenever `window` can retain them all. With the incremental cross-check
    on, both readings are compared with the whole transcript's.
    """

    retained = retained_generation_turns(
        state,
        before_seq=before_seq,
        windows=(window,),
        history=history,
    )
    oldest = _oldest_generation_turn(state, before_seq=before_seq, history=history)
    turns = (
        retained
        if oldest is None or (retained and retained[0].step_id == oldest.step_id)
        else (oldest, *retained)
    )
    if cross_check_incremental_state():
        whole = run_generation_turns(
            state,
            prior_steps=state.prior_history_steps(before_seq=before_seq),
            history=history,
        )
        if window.retain(whole) != window.retain(turns) or whole[:1] != turns[:1]:
            raise IncrementalStateDiverged(
                "prompt_generation_turns: the turns a prompt reads differ from "
                f"the whole transcript's; before_seq={int(before_seq)}"
            )
    return turns


def _oldest_generation_turn(
    state: ContextState,
    *,
    before_seq: StepSeq,
    history: CodeHistoryState,
) -> AgentGenerationTurn | None:
    """The Task's first turn, read from the first Step not summarized away."""

    cursor = history.compacted_until_step_index
    summarized_through = (
        cursor
        if cursor is not None
        and history.compacted_prefix_mode
        is CompactablePrefixMode.RETAINED_TURNS_SUMMARY
        else None
    )
    for step in state.prior_history_steps(
        before_seq=before_seq,
        at_or_above=(
            None if summarized_through is None else StepSeq(int(summarized_through) + 1)
        ),
    ):
        turns = run_generation_turns(state, prior_steps=(step,), history=history)
        if turns:
            return turns[0]
    return None


def _floor(window: RetainedTurnWindow) -> int | None:
    if window.mode is RetainedTurnWindowMode.JUMPING:
        return window.floor or 0
    return None


def retained_turns_compactable_source(
    turns: tuple[AgentGenerationTurn, ...],
    *,
    history: CodeHistoryState,
    replays_calls: bool,
) -> CompactableSource:
    """Project one Task's retained transcript as the shared authority reads it.

    An ordinary turn renders as the text the Provider was charged for. A failed
    Compression Step renders as its failure fact and recorded call. Its
    compaction-source request stays on the canonical prompt record and is not
    part of a later compactable source.
    """

    return CompactableSource(
        mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
        already_compacted_text=render_compacted_transcript(history) or "",
        entries=tuple(
            CompactableSourceEntry(
                step_index=turn.step_index,
                rendered_text=render_generation_turn(turn, replays_calls=replays_calls),
            )
            for turn in turns
        ),
    )


def summary_seen_by_latest_prompt(
    state: ContextState,
    *,
    prior_steps: tuple[StepProjection, ...],
) -> CodeHistoryState:
    """The transcript summary the latest recorded prompt carried.

    A summary is applied when its Compression Step completes, after that
    Step's own prompt was sent, so a prompt carried the summary of the latest
    completed summarizing Compression Step before it. Each summary subsumes
    the one before, so that one result is the whole of it.
    """

    latest_prompt_seq = next(
        (
            int(step.seq)
            for step in reversed(prior_steps)
            if step.step_id in state.step_prompts
        ),
        None,
    )
    if latest_prompt_seq is None:
        return state.conversation.code_history
    for step in reversed(prior_steps):
        if int(step.seq) >= latest_prompt_seq:
            continue
        plan = step.code_history_compaction
        execution = step.execution
        if (
            step.mode is StepMode.COMPRESSION
            and step.terminal is not None
            and step.terminal.kind is StepTerminalKind.COMPLETED
            and plan is not None
            and plan.mode is CompactablePrefixMode.RETAINED_TURNS_SUMMARY
            and execution is not None
            and execution.code_history_compaction_result is not None
        ):
            return CodeHistoryState(
                compacted_text=execution.code_history_compaction_result,
                compacted_until_step_index=plan.source_step_range.end_step_index,
                compacted_prefix_mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
            )
    return CodeHistoryState()


def render_generation_turn(turn: AgentGenerationTurn, *, replays_calls: bool) -> str:
    """The exact text one retained turn contributed to the conversation.

    With ``replays_calls`` the turn's call is counted too. Whether it is
    actually replayed also depends on its successor being the next item,
    which is a fact of the window rather than of the turn, so the one Step
    whose successor left no turn is counted as though it were.
    """

    parts = [turn.mailbox_content, turn.observations_content]
    if turn.completion is not None:
        parts.append(turn.completion.content)
        call = executed_call(turn.completion)
        if replays_calls and call is not None:
            parts.append(replayed_call_text(call))
    return _TURN_PART_SEPARATOR.join(part for part in parts if part)


def _summarized_away(step: StepProjection, history: CodeHistoryState) -> bool:
    if (
        history.compacted_prefix_mode
        is not CompactablePrefixMode.RETAINED_TURNS_SUMMARY
    ):
        return False
    cursor = history.compacted_until_step_index
    return cursor is not None and step.seq <= cursor


def _requeued_after_interruption(step: StepProjection) -> bool:
    """True for a prior Step interrupted-recovery settled before its code ran.

    ``interruption.inbox_disposition`` is ``REQUEUED`` exactly when
    ``plan_interrupted_step_recovery`` found no operation beyond the Step's
    own decision -- the durable fact that its code never began, independent
    of whether that decision was ever requested, or even completed. A Step
    with a decision that did complete but whose code never ran is this case
    too; it must not be told apart from one with no decision at all.
    """

    terminal = step.terminal
    if terminal is None or terminal.interruption is None:
        return False
    return (
        terminal.interruption.inbox_disposition is InterruptedInboxDisposition.REQUEUED
    )


def _recorded_completion(operation: OperationRecord) -> ModelCompletion | None:
    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    try:
        return ModelCompletion.model_validate(operation.succeeded_result.value)
    except ValidationError as error:
        raise ValueError(
            "task_transcript: committed ModelCompletion is invalid; "
            f"operation_id={operation.operation_id!r} reason={error}"
        ) from error


__all__ = [
    "prompt_generation_turns",
    "render_generation_turn",
    "retained_generation_turns",
    "retained_turns_compactable_source",
    "run_generation_turns",
    "summary_seen_by_latest_prompt",
]
