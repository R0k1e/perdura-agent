"""One native Run decision for maintenance, compression and Step windows.

A budget crossing and a provider overflow rejection enter the same remedy.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistoryCompactionRequest,
    CompactablePrefixMode,
    CompactionTarget,
)
from perdura.kernel.execution.code_history_state import (
    advance_code_history_window,
    code_history_compactable_source,
    render_compacted_transcript,
)
from perdura.kernel.execution.compactable_prefix import (
    CompactableSource,
    build_compaction_request,
    compaction_budget_crossed,
    plan_compactable_prefix,
)
from perdura.kernel.execution.models import ErrorCategory, StepTerminalKind
from perdura.kernel.execution.usage import (
    BOOTSTRAP_CHARACTERS_PER_TOKEN,
    CharactersPerTokenRatio,
    characters_per_token_ratio,
    most_recent_measured_input_tokens,
    most_recent_step_context_overflow,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.kernel.run.cadoc_jump import ordinary_jump_window
from perdura.kernel.run.compression_continuation import (
    compression_request_continuation,
    compression_rounds_exhausted,
)
from perdura.kernel.run.context_budget import (
    estimated_input_tokens_for_window,
    fits_context_budget,
    one_more_step_growth_tokens,
    projected_target_text,
)
from perdura.kernel.run.context_budget_unrelievable import (
    RECORD_CONTEXT_BUDGET_UNRELIEVABLE,
    RecordContextBudgetUnrelievable,
)
from perdura.kernel.run.continuation import RunContinuation, required_attempt
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.inbox_lane import (
    pending_inbox_ids_for_mode,
    pending_lane_from,
    step_mode_for_run,
)
from perdura.kernel.run.inbox_projection import deliverable_wake_message_ids
from perdura.kernel.run.maintenance_continuation import (
    MaintenanceContinuationPlanner,
    ceiling_triggered_maintenance_pending,
    maintenance_request_continuation,
)
from perdura.kernel.run.maintenance_round import (
    is_idle_maintenance,
)
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.special_requests import RunCompressionRequested
from perdura.kernel.run.transcript import (
    retained_generation_turns,
    retained_turns_compactable_source,
    run_generation_turns,
    summary_seen_by_latest_prompt,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepSeq,
)

_ABSENT_MODEL_CONTEXT_WINDOW = 128_000


@dataclass(frozen=True)
class RunStepAdmission:
    mode: StepMode
    retained_turn_window: RetainedTurnWindow
    inbox_message_ids: tuple[MessageId, ...]
    wake_message_ids: tuple[MessageId, ...]
    code_history_compaction: CodeHistoryCompactionPlan | None


@dataclass(frozen=True)
class RunAdmissionFailure:
    error: RunFailure


@dataclass(frozen=True)
class _BudgetRemedy:
    window: RetainedTurnWindow
    compaction: CodeHistoryCompactionRequest | None = None
    unrelievable_crossing: bool = False


@dataclass(frozen=True)
class _Pressure:
    """Why an admission enters the one context remedy, and what it measured."""

    context_window: int
    measured_input_tokens: int | None
    ratio: float
    projected_history: CodeHistoryState
    source: CompactableSource
    projected_tokens: int
    # The provider refused the latest Step's prompt as too long: the admitted
    # prompt does not fit, whatever the projection says.
    overflowed: bool
    # The projection crossed the budget.
    crossed: bool
    # A summarizing Task's floor wants to move past what is summarized.
    evicting_unsummarized: bool


_OVERFLOW_UNRECOVERABLE_SUMMARY = (
    "context_overflow_unrecoverable: no retained turn can be evicted "
    "while preserving a retryable prompt"
)
_OVERFLOW_UNRECOVERABLE = RunAdmissionFailure(
    error=RunFailure(
        category=ErrorCategory.RESOURCE_EXHAUSTED,
        developer=DeveloperDiagnostic(summary=_OVERFLOW_UNRECOVERABLE_SUMMARY),
        agent_sentence=stated_text_sentence(
            None,
            _OVERFLOW_UNRECOVERABLE_SUMMARY,
            FailureClause.DID_NOT_COMPLETE,
            subject="This Agent",
        ),
        exit_code=1,
        limit=RunLimit.CONTEXT_WINDOW,
    )
)


class CurrentStateRunContinuationPlanner:
    def __init__(
        self,
        *,
        message_definitions: EffectiveMessageDefinitionRegistry,
        retained_turn_window: RetainedTurnWindow,
        compactable_prefix_mode: CompactablePrefixMode,
        context_budget_measured_factor: float,
        context_budget_estimated_factor: float,
        model_context_windows: Mapping[str, int],
        code_context_keep_steps: int,
        maintenance_planner: MaintenanceContinuationPlanner = (
            maintenance_request_continuation
        ),
        replay_retained_calls: bool,
    ) -> None:
        if retained_turn_window.mode is RetainedTurnWindowMode.BOUNDED:
            raise ValueError(
                "CurrentStateRunContinuationPlanner window template must be "
                "UNBOUNDED or JUMPING"
            )
        if (
            retained_turn_window.is_unbounded
            and compactable_prefix_mode is CompactablePrefixMode.CODE_HISTORY_INDEX
        ):
            raise ValueError(
                "CurrentStateRunContinuationPlanner: an unbounded window evicts "
                "nothing into Code History, so it summarizes its transcript"
            )
        if code_context_keep_steps < 0:
            raise ValueError(
                "CurrentStateRunContinuationPlanner history limits must be "
                "non-negative; "
                f"code_context_keep_steps={code_context_keep_steps}"
            )
        if not (0.0 < context_budget_measured_factor <= 1.0):
            raise ValueError(
                "CurrentStateRunContinuationPlanner.context_budget_measured_factor "
                f"must be in (0.0, 1.0]; received={context_budget_measured_factor}"
            )
        if not (0.0 < context_budget_estimated_factor <= 1.0):
            raise ValueError(
                "CurrentStateRunContinuationPlanner.context_budget_estimated_factor "
                f"must be in (0.0, 1.0]; received={context_budget_estimated_factor}"
            )
        self._message_definitions = message_definitions
        self._pending_lane = pending_lane_from(message_definitions)
        self._retained_turn_window = retained_turn_window
        self._compactable_prefix_mode = compactable_prefix_mode
        self._context_budget_measured_factor = context_budget_measured_factor
        self._context_budget_estimated_factor = context_budget_estimated_factor
        self._model_context_windows = dict(model_context_windows)
        self._code_context_keep_steps = code_context_keep_steps
        self._maintenance_planner = maintenance_planner
        # Sizes the retained turns the way the directive builder's window
        # policy renders them, from the same Instance setting.
        self._replay_retained_calls = replay_retained_calls

    @property
    def _summarizes(self) -> bool:
        return self._compactable_prefix_mode.target is CompactionTarget.RETAINED_TURNS

    def _context_window_for(self, model_id: str | None) -> int:
        """The Run's model's configured context_window, or the declared
        fallback when that model has no configured entry at all
        (TOKEN-BUDGET-003)."""
        return (
            _ABSENT_MODEL_CONTEXT_WINDOW
            if model_id is None
            else self._model_context_windows.get(model_id, _ABSENT_MODEL_CONTEXT_WINDOW)
        )

    def _fits(self, tokens: int, *, context_window: int) -> bool:
        return fits_context_budget(
            tokens,
            context_window=context_window,
            context_budget_measured_factor=self._context_budget_measured_factor,
            context_budget_estimated_factor=self._context_budget_estimated_factor,
        )

    def idle_maintenance_fits(self, state: ContextState, run: RunRecord) -> bool:
        window = self._current_window(state)
        next_index = state.next_step_seq()
        pressure = self._pressure(
            state,
            run,
            next_index=next_index,
            prior_steps=state.prior_history_steps(before_seq=next_index),
            current_window=window,
            admitted_window=window,
            evicting_unsummarized=False,
        )
        return not pressure.crossed and not pressure.overflowed

    def plan(
        self,
        state: ContextState,
        run: RunRecord,
        *,
        enabling_message_id: MessageId,
        occurred_at: OccurredAt,
    ) -> RunStepAdmission | RunContinuation | RunAdmissionFailure:
        """Derive the one Step-scope continuation this Run's state calls for.

        Compression, maintenance, and Step start are
        one choice rather than three: they answer the same enabling Message, and
        whichever is admitted settles before the next is derived.
        """

        if (
            state.run(run.invocation.run_id) != run
            or run.phase is not RunPhase.RUNNING
            or state.has_active_step()
        ):
            raise ValueError(
                "Continuation requires its actual running Run between Steps"
            )
        next_index = state.next_step_seq()
        prior_steps = state.prior_history_steps(before_seq=next_index)
        current_window = self._current_window(state)
        upcoming_mode = step_mode_for_run(state, run, self._pending_lane)
        if is_idle_maintenance(run.invocation) and upcoming_mode is StepMode.NORMAL:
            request = self._maintenance_planner(
                state,
                run,
                definitions=self._message_definitions,
                enabling_message_id=enabling_message_id,
                occurred_at=occurred_at,
            )
            if request is None:
                raise ValueError("Idle Maintenance requires its outstanding round")
            return request
        compression_just_ran = (
            bool(prior_steps) and prior_steps[-1].mode is StepMode.COMPRESSION
        )
        if compression_just_ran and upcoming_mode is StepMode.NORMAL:
            previous = prior_steps[-1]
            if (
                previous.terminal is not None
                and previous.terminal.kind is StepTerminalKind.FAILED
                and previous.code_history_compaction is not None
                and not compression_rounds_exhausted(state, run)
            ):
                return compression_request_continuation(
                    run,
                    plan=previous.code_history_compaction,
                    enabling_message_id=enabling_message_id,
                    occurred_at=occurred_at,
                )
        ceiling_window, admitted_window = self._admission_windows(
            state,
            current_window=current_window,
            next_index=next_index,
            prior_steps=prior_steps,
            upcoming_mode=upcoming_mode,
            compression_just_ran=compression_just_ran,
        )
        # A summarizing Task's floor never passes what its summary covers:
        # a turn leaves its window only through a Compression Step.
        held_window = self._held_window(
            state, current_window=current_window, window=admitted_window
        )
        evicting_unsummarized = held_window != admitted_window
        admitted_window = held_window
        # MAINT-001/003, see ceiling_triggered_maintenance_pending's docstring.
        if ceiling_triggered_maintenance_pending(
            upcoming_mode=upcoming_mode,
            compression_just_ran=compression_just_ran,
            current_window=current_window,
            ceiling_window=ceiling_window,
            accumulated_normal_steps=len(
                state.step_progress_history().normal_since_maintenance
            ),
        ):
            ceiling_maintenance = self._maintenance_planner(
                state,
                run,
                definitions=self._message_definitions,
                enabling_message_id=enabling_message_id,
                occurred_at=occurred_at,
            )
            if ceiling_maintenance is not None:
                return ceiling_maintenance
        compression_ids = pending_inbox_ids_for_mode(
            state,
            run,
            StepMode.COMPRESSION,
            self._pending_lane,
        )
        if (
            not isinstance(run.driver, LlmDriverSpec)
            or compression_ids
            or upcoming_mode is not StepMode.NORMAL
        ):
            return self._admission(state, run, upcoming_mode, admitted_window)
        pressure = self._pressure(
            state,
            run,
            next_index=next_index,
            prior_steps=prior_steps,
            current_window=current_window,
            admitted_window=admitted_window,
            evicting_unsummarized=evicting_unsummarized,
        )
        if not (
            pressure.crossed or pressure.overflowed or pressure.evicting_unsummarized
        ):
            return self._admission(state, run, upcoming_mode, admitted_window)
        remedy = self._remedy(
            state,
            run,
            pressure,
            next_index=next_index,
            prior_steps=prior_steps,
            current_window=current_window,
            admitted_window=admitted_window,
            compression_just_ran=compression_just_ran,
            enabling_message_id=enabling_message_id,
            occurred_at=occurred_at,
        )
        if isinstance(remedy, RunContinuation | RunAdmissionFailure):
            return remedy
        if remedy.unrelievable_crossing:
            crossing = self._unrelievable_continuation(
                state,
                run,
                next_index=next_index,
                projected_tokens=pressure.projected_tokens,
                context_window=pressure.context_window,
                enabling_message_id=enabling_message_id,
                occurred_at=occurred_at,
            )
            if crossing is not None:
                return crossing
        if remedy.compaction is not None:
            return compression_request_continuation(
                run,
                plan=remedy.compaction.plan,
                enabling_message_id=enabling_message_id,
                occurred_at=occurred_at,
            )
        return self._admission(state, run, upcoming_mode, remedy.window)

    def _unrelievable_continuation(
        self,
        state: ContextState,
        run: RunRecord,
        *,
        next_index: StepSeq,
        projected_tokens: int,
        context_window: int,
        enabling_message_id: MessageId,
        occurred_at: OccurredAt,
    ) -> RunContinuation | None:
        # Record the crossing exactly once per admission it answers
        # (APPEND-016): if this same Step index has already recorded
        # one, the last resort below already reflects it and this
        # admission proceeds ordinarily. Otherwise, record it first --
        # the turns are dropped on the very next admission for this same
        # Step, once the fact has committed.
        already_recorded = any(
            int(entry.step_index) == int(next_index)
            for entry in state.conversation.context_budget_crossings
        )
        if not already_recorded:
            return _budget_continuation(
                run,
                step_index=next_index,
                projected_tokens=projected_tokens,
                context_window=context_window,
                enabling_message_id=enabling_message_id,
                occurred_at=occurred_at,
            )
        return None

    def _pressure(
        self,
        state: ContextState,
        run: RunRecord,
        *,
        next_index: StepSeq,
        prior_steps: tuple[StepProjection, ...],
        current_window: RetainedTurnWindow,
        admitted_window: RetainedTurnWindow,
        evicting_unsummarized: bool,
    ) -> _Pressure:
        effective_model_id = run.effective_model_id
        context_window = self._context_window_for(effective_model_id)
        context_id = state.record.context_id
        measured_input_tokens = (
            None
            if effective_model_id is None
            else most_recent_measured_input_tokens(state, effective_model_id)
        )
        ratio = (
            CharactersPerTokenRatio(
                value=BOOTSTRAP_CHARACTERS_PER_TOKEN, is_bootstrap=True
            )
            if effective_model_id is None
            else characters_per_token_ratio(
                state, context_id, model_id=effective_model_id
            )
        )
        # The projection at the floor the ordinary rules admit answers
        # whether the budget is crossed; a crossing projects the
        # candidates its remedy chooses among.
        projected_history, source, projected_tokens = self._projected_step_tokens(
            state,
            run=run,
            next_index=next_index,
            prior_steps=prior_steps,
            previous_window=self._seen_window(state, current_window),
            window=admitted_window,
            measured_input_tokens=measured_input_tokens,
            ratio=ratio.value,
        )
        return _Pressure(
            context_window=context_window,
            measured_input_tokens=measured_input_tokens,
            ratio=ratio.value,
            projected_history=projected_history,
            source=source,
            projected_tokens=projected_tokens,
            overflowed=most_recent_step_context_overflow(state),
            crossed=compaction_budget_crossed(
                context_window=context_window,
                context_budget_measured_factor=self._context_budget_measured_factor,
                context_budget_estimated_factor=self._context_budget_estimated_factor,
                measured_input_tokens=measured_input_tokens,
                estimated_input_tokens=projected_tokens,
            ),
            evicting_unsummarized=evicting_unsummarized,
        )

    def _admission_windows(
        self,
        state: ContextState,
        *,
        current_window: RetainedTurnWindow,
        next_index: StepSeq,
        prior_steps: tuple[StepProjection, ...],
        upcoming_mode: StepMode,
        compression_just_ran: bool,
    ) -> tuple[RetainedTurnWindow, RetainedTurnWindow]:
        # The ordinary floor move is CADOC's crossing or the ceiling span,
        # whichever first. `advance` still answers only the span
        # (APPEND-014). A Maintenance Step rides the unchanged floor (it
        # never advances one of its own -- APPEND-011, MAINT-001). A
        # Compression Step is admitted at the bound, the Code History its
        # plan was made against, and the very next admission after it must
        # force one regardless: the APPEND-012 front freezes would otherwise
        # keep showing the larger, pre-compaction Code History until a later
        # jump.
        ceiling_window = (
            current_window
            if current_window.is_unbounded
            else ordinary_jump_window(
                state,
                current_window=current_window,
                next_index=int(next_index),
                prior_steps=prior_steps,
            )
        )
        if (
            compression_just_ran or upcoming_mode is StepMode.COMPRESSION
        ) and not current_window.is_unbounded:
            ceiling_window = current_window.jump_to_bound(int(next_index))
        admitted_window = (
            current_window if upcoming_mode is StepMode.MAINTENANCE else ceiling_window
        )
        return ceiling_window, admitted_window

    def _held_window(
        self,
        state: ContextState,
        *,
        current_window: RetainedTurnWindow,
        window: RetainedTurnWindow,
    ) -> RetainedTurnWindow:
        """``window`` with a summarizing Task's floor held at what is summarized.

        The floor may stand at most one past the summary's cursor (or where it
        already stands), so the turns a jump would evict stay in the prompt
        until a Compression Step has summarized them; a Compression Step is
        therefore admitted with every turn it is asked to summarize in view.
        """

        if not self._summarizes or window.mode is not RetainedTurnWindowMode.JUMPING:
            return window
        history = state.conversation.code_history
        cursor = (
            history.compacted_until_step_index
            if history.compacted_prefix_mode
            is CompactablePrefixMode.RETAINED_TURNS_SUMMARY
            else None
        )
        limit = max(
            current_window.floor or 0,
            0 if cursor is None else int(cursor) + 1,
        )
        if (window.floor or 0) <= limit:
            return window
        return RetainedTurnWindow.jumping(
            bound=window.bound or 0, ceiling=window.ceiling or 0, floor=limit
        )

    def _remedy(
        self,
        state: ContextState,
        run: RunRecord,
        pressure: _Pressure,
        *,
        next_index: StepSeq,
        prior_steps: tuple[StepProjection, ...],
        current_window: RetainedTurnWindow,
        admitted_window: RetainedTurnWindow,
        compression_just_ran: bool,
        enabling_message_id: MessageId,
        occurred_at: OccurredAt,
    ) -> _BudgetRemedy | RunContinuation | RunAdmissionFailure:
        """The one answer to a crossing, an overflow, or a pending eviction.

        Compaction is the remedy: a Compression Step replaces a prefix with
        what the model writes, and the runtime chooses only the prefix. A jump
        that already fits is taken first where the evicted turns stay
        indexed. Dropping turns without a replacement is the recorded last
        resort, once compaction is unavailable or has not made the prompt fit.
        """

        def fits(tokens: int) -> bool:
            return self._fits(tokens, context_window=pressure.context_window)

        headroom_maintenance = partial(
            self._headroom_maintenance,
            state,
            run,
            prior_steps=prior_steps,
            context_window=pressure.context_window,
            measured_input_tokens=pressure.measured_input_tokens,
            ratio=pressure.ratio,
            enabling_message_id=enabling_message_id,
            occurred_at=occurred_at,
        )
        # Maintenance rides a remedy only on a measured crossing it has room
        # for; an overflow has no confirmed size to judge room by.
        may_ride = (
            pressure.crossed and not pressure.overflowed and not compression_just_ran
        )
        compaction_available = not compression_just_ran and not (
            compression_rounds_exhausted(state, run)
        )
        if self._summarizes:
            fits_now = not pressure.overflowed and fits(pressure.projected_tokens)
            if fits_now and not pressure.evicting_unsummarized:
                return _BudgetRemedy(admitted_window)
            plan = (
                plan_compactable_prefix(
                    pressure.source,
                    keep_steps=self._summary_keep_steps(
                        pressure.source,
                        current_window=current_window,
                        next_index=next_index,
                    ),
                )
                if compaction_available
                else None
            )
            if plan is not None:
                if may_ride:
                    maintenance = headroom_maintenance()
                    if maintenance is not None:
                        return maintenance
                return _BudgetRemedy(
                    admitted_window,
                    compaction=build_compaction_request(pressure.source, plan=plan),
                )
            if fits_now:
                # Only an eviction was pending and nothing can summarize it
                # now: the floor holds.
                return _BudgetRemedy(admitted_window)
            above = admitted_window
        else:
            jumped_window = admitted_window.jump_to_bound(int(next_index))
            _jumped_history, jumped_source, jumped_tokens = (
                (pressure.projected_history, pressure.source, pressure.projected_tokens)
                if jumped_window == admitted_window
                else self._projected_step_tokens(
                    state,
                    run=run,
                    next_index=next_index,
                    prior_steps=prior_steps,
                    previous_window=self._seen_window(state, current_window),
                    window=jumped_window,
                    measured_input_tokens=pressure.measured_input_tokens,
                    ratio=pressure.ratio,
                )
            )
            if jumped_window.floor != admitted_window.floor and fits(jumped_tokens):
                # The long outputs slide out into Code History, where the
                # index keeps them; Maintenance rides the jump when the
                # confirmed size has room, and the next admission takes it.
                if may_ride:
                    maintenance = headroom_maintenance()
                    if maintenance is not None:
                        return maintenance
                return _BudgetRemedy(jumped_window)
            if not pressure.overflowed and fits(pressure.projected_tokens):
                return _BudgetRemedy(admitted_window)
            if compaction_available:
                plan = self._index_plan(
                    jumped_source,
                    jumped_tokens=jumped_tokens,
                    ratio=pressure.ratio,
                    fits=fits,
                )
                if plan is not None:
                    if may_ride:
                        maintenance = headroom_maintenance()
                        if maintenance is not None:
                            return maintenance
                    return _BudgetRemedy(
                        admitted_window,
                        compaction=build_compaction_request(jumped_source, plan=plan),
                    )
            above = jumped_window
        fit_window = self._smallest_fitting_window(
            state,
            run=run,
            next_index=next_index,
            prior_steps=prior_steps,
            current_window=current_window,
            above=above,
            measured_input_tokens=pressure.measured_input_tokens,
            ratio=pressure.ratio,
            fits=fits,
        )
        if fit_window is None:
            if pressure.overflowed:
                return _OVERFLOW_UNRECOVERABLE
            fit_window = self._narrowest_window(above, next_index=next_index)
        return _BudgetRemedy(fit_window, unrelievable_crossing=True)

    def _summary_keep_steps(
        self,
        source: CompactableSource,
        *,
        current_window: RetainedTurnWindow,
        next_index: StepSeq,
    ) -> int:
        """How many of a summary source's newest turns stay raw.

        None for an unbounded window: the whole history before this Step is
        summarized. A jumping window keeps the turns at or above the floor the
        Step after the Compression Step lands on, so the summary covers
        exactly what that jump evicts.
        """

        if current_window.is_unbounded:
            return 0
        landing = current_window.jump_to_bound(int(next_index) + 1).floor or 0
        return sum(1 for entry in source.entries if int(entry.step_index) >= landing)

    def _index_plan(
        self,
        source: CompactableSource,
        *,
        jumped_tokens: int,
        ratio: float,
        fits: Callable[[int], bool],
    ) -> CodeHistoryCompactionPlan | None:
        """The Code History prefix one Compression Step replaces.

        Everything beyond the newest `code_context_keep_steps` entries when
        that much could make the prompt fit, and otherwise the whole Code
        History. None only when Code History holds no entry.
        """

        kept = plan_compactable_prefix(source, keep_steps=self._code_context_keep_steps)
        if kept is not None and fits(
            max(0, jumped_tokens - math.ceil(kept.source_characters / ratio))
        ):
            return kept
        return plan_compactable_prefix(source, keep_steps=0)

    def _admission(
        self,
        state: ContextState,
        run: RunRecord,
        mode: StepMode,
        window: RetainedTurnWindow,
    ) -> RunStepAdmission:
        inbox_ids = pending_inbox_ids_for_mode(state, run, mode, self._pending_lane)
        wake_ids = frozenset(
            deliverable_wake_message_ids(state, run, self._message_definitions)
        )
        plan = None
        if mode is StepMode.COMPRESSION:
            plans = tuple(
                payload.plan
                for message_id in inbox_ids
                if isinstance(
                    (
                        payload := state.inbox.frame(message_id)
                        .framed_message(self._message_definitions)[1]
                        .data
                    ),
                    RunCompressionRequested,
                )
            )
            if len(plans) != 1:
                raise ValueError(
                    "Compression admission requires exactly one actual pending plan"
                )
            plan = plans[0]
        return RunStepAdmission(
            mode=mode,
            retained_turn_window=window,
            inbox_message_ids=inbox_ids,
            wake_message_ids=tuple(
                message_id for message_id in inbox_ids if message_id in wake_ids
            ),
            code_history_compaction=plan,
        )

    def _headroom_maintenance(
        self,
        state: ContextState,
        run: RunRecord,
        *,
        prior_steps: tuple[StepProjection, ...],
        context_window: int,
        measured_input_tokens: int | None,
        ratio: float,
        enabling_message_id: MessageId,
        occurred_at: OccurredAt,
    ) -> RunContinuation | None:
        """Maintenance riding a budget remedy, when there is room (MAINT-002).

        Sole criterion: token headroom -- one ordinary Step's typical growth
        on the last *confirmed* size (`measured_input_tokens`, never the
        crossing projection, which already carries this Step's growth).
        Room -> Maintenance rides the unchanged floor and the remedy is
        re-derived fresh next admission. No room, or no evidence to judge
        by -> None, and the remedy proceeds.
        """

        growth_tokens = one_more_step_growth_tokens(
            state, prior_steps=prior_steps, ratio=ratio
        )
        if growth_tokens is None or compaction_budget_crossed(
            context_window=context_window,
            context_budget_measured_factor=self._context_budget_measured_factor,
            context_budget_estimated_factor=self._context_budget_estimated_factor,
            measured_input_tokens=measured_input_tokens,
            estimated_input_tokens=(measured_input_tokens or 0) + growth_tokens,
        ):
            return None
        return self._maintenance_planner(
            state,
            run,
            definitions=self._message_definitions,
            enabling_message_id=enabling_message_id,
            occurred_at=occurred_at,
        )

    def _smallest_fitting_window(
        self,
        state: ContextState,
        *,
        run: RunRecord,
        next_index: StepSeq,
        prior_steps: tuple[StepProjection, ...],
        current_window: RetainedTurnWindow,
        above: RetainedTurnWindow,
        measured_input_tokens: int | None,
        ratio: float,
        fits: Callable[[int], bool],
    ) -> RetainedTurnWindow | None:
        """The first narrower window than `above` whose projection fits.

        A jumping window searches floors upward from its own; an unbounded
        one narrows to a counted window for this one prompt, from one turn
        fewer down to none. None when no narrower window fits, or `above`
        retains no turn to drop.
        """

        retained = above.retain(
            retained_generation_turns(
                state,
                before_seq=next_index,
                windows=(above,),
                history=state.conversation.code_history,
            )
        )
        for candidate in self._narrower_windows(
            state, above=above, next_index=next_index
        ):
            if candidate.retain(retained) == retained:
                continue
            _history, _source, tokens = self._projected_step_tokens(
                state,
                run=run,
                next_index=next_index,
                prior_steps=prior_steps,
                previous_window=self._seen_window(state, current_window),
                window=candidate,
                measured_input_tokens=measured_input_tokens,
                ratio=ratio,
            )
            if fits(tokens):
                return candidate
        return None

    def _narrower_windows(
        self,
        state: ContextState,
        *,
        above: RetainedTurnWindow,
        next_index: StepSeq,
    ) -> tuple[RetainedTurnWindow, ...]:
        retained = above.retain(
            retained_generation_turns(
                state,
                before_seq=next_index,
                windows=(above,),
                history=state.conversation.code_history,
            )
        )
        if not retained:
            return ()
        if above.mode is RetainedTurnWindowMode.JUMPING:
            return tuple(
                RetainedTurnWindow.jumping(
                    bound=above.bound or 0, ceiling=above.ceiling or 0, floor=floor
                )
                for floor in range((above.floor or 0) + 1, int(next_index) + 1)
            )
        return tuple(
            RetainedTurnWindow.bounded(count)
            for count in range(len(retained) - 1, -1, -1)
        )

    @staticmethod
    def _narrowest_window(
        above: RetainedTurnWindow, *, next_index: StepSeq
    ) -> RetainedTurnWindow:
        """The window that retains no prior turn at all."""

        if above.mode is RetainedTurnWindowMode.JUMPING:
            return RetainedTurnWindow.jumping(
                bound=above.bound or 0,
                ceiling=above.ceiling or 0,
                floor=int(next_index),
            )
        return RetainedTurnWindow.bounded(0)

    @staticmethod
    def _seen_window(
        state: ContextState, current_window: RetainedTurnWindow
    ) -> RetainedTurnWindow:
        """The window the previous prompt retained its turns under.

        The current window, except after a counted narrowing: that one prompt
        retained fewer turns, and the ones it dropped enter again now.
        """

        recorded = state.conversation.latest_window
        if recorded is not None and recorded.mode is RetainedTurnWindowMode.BOUNDED:
            return recorded
        return current_window

    def _current_window(self, state: ContextState) -> RetainedTurnWindow:
        """The conversation's current window: composition-time bound and
        ceiling, the lineage's own recorded floor (PROMPT-TAIL-005).

        A conversation with no recorded Step starts at floor 0. The bound and ceiling
        always reflect this builder's own configured settings, on the same
        freshness terms as every other setting it holds; only the floor is
        ever read back from a durable record rather than recomputed.
        """

        if self._retained_turn_window.is_unbounded:
            return self._retained_turn_window
        bound = self._retained_turn_window.bound or 0
        ceiling = self._retained_turn_window.ceiling
        recorded = state.conversation.latest_window
        floor = (
            recorded.floor or 0
            if recorded is not None and not recorded.is_unbounded
            else 0
        )
        return RetainedTurnWindow.jumping(
            bound=bound,
            ceiling=ceiling or bound,
            floor=floor,
        )

    def _projected_step_tokens(
        self,
        state: ContextState,
        *,
        run: RunRecord,
        next_index: StepSeq,
        prior_steps: tuple[StepProjection, ...],
        previous_window: RetainedTurnWindow,
        window: RetainedTurnWindow,
        measured_input_tokens: int | None,
        ratio: float,
    ) -> tuple[CodeHistoryState, CompactableSource, int]:
        """This Run's next prompt, projected as if admitted under ``window``.

        The one place a candidate window's own cost is projected
        (PROMPT-TAIL-006): the unchanged-floor budget question and every
        remedy's candidate ask it.
        ``previous_window`` applied to the turns the previous prompt could
        see (dropping this admission's own newly completed Step) is what the
        previous Step's prompt actually retained; ``window`` applied to every
        currently available turn is what this candidate retains. The newly
        completed Step's own turn is therefore always "entering" at an
        unchanged floor, exactly the ordinary per-Step growth this projection
        must count once. A summary that replaced turns since the previous
        prompt makes those turns leave and its own text enter.
        """

        floor = window.evicted_before(int(next_index))
        history = state.conversation.code_history
        first_unrecorded = (
            int(history.raw_tail[-1].step_index) + 1
            if history.raw_tail
            else 0
            if history.compacted_until_step_index is None
            else int(history.compacted_until_step_index) + 1
        )
        projected_history = advance_code_history_window(
            history,
            current_step_index=next_index,
            retained_turn_window=window,
            steps=()
            if floor is None
            else state.prior_history_steps(
                before_seq=StepSeq(floor),
                at_or_above=StepSeq(first_unrecorded),
            ),
        )
        source = self._compactable_source(
            state,
            prior_steps=prior_steps,
            projected_history=projected_history,
        )
        turns = retained_generation_turns(
            state,
            before_seq=next_index,
            windows=(previous_window, window),
            history=projected_history,
        )
        previous_history = (
            summary_seen_by_latest_prompt(state, prior_steps=prior_steps)
            if self._summarizes
            else projected_history
        )
        seen_turns = (
            turns
            if previous_history.compacted_until_step_index
            == projected_history.compacted_until_step_index
            else retained_generation_turns(
                state,
                before_seq=next_index,
                windows=(previous_window,),
                history=previous_history,
            )
        )
        # The newly completed Step's own turn is the one the previous
        # prompt could not have retained.
        previous_turns = (
            seen_turns[:-1]
            if seen_turns
            and prior_steps
            and seen_turns[-1].step_id == prior_steps[-1].step_id
            else seen_turns
        )
        previous_prompt = (
            state.step_prompts.get(prior_steps[-1].step_id) if prior_steps else None
        )
        # An isolated source request carries no retained history. Read that
        # recorded fact rather than inferring it from the Step's lane: a failed
        # compression can still have measured a prompt with retained turns.
        previous_retained = (
            ()
            if previous_prompt is not None
            and previous_prompt.sizes.retained_history.characters == 0
            else previous_window.retain(previous_turns)
        )
        tokens = estimated_input_tokens_for_window(
            state,
            prior_steps=prior_steps,
            projected_target_text=projected_target_text(
                mode=self._compactable_prefix_mode,
                projected_history=projected_history,
            ),
            previous_retained=previous_retained,
            candidate_retained=window.retain(turns),
            measured_input_tokens=measured_input_tokens,
            mode=self._compactable_prefix_mode,
            previous_summary_characters=len(
                render_compacted_transcript(previous_history) or ""
            ),
            ratio=ratio,
            replays_calls=self._replay_retained_calls,
        )
        return projected_history, source, tokens

    def _compactable_source(
        self,
        state: ContextState,
        *,
        prior_steps: tuple[StepProjection, ...],
        projected_history: CodeHistoryState,
    ) -> CompactableSource:
        """Which prefix of this Run's past this run offers for replacement."""

        if self._compactable_prefix_mode.target is CompactionTarget.CODE_HISTORY:
            return code_history_compactable_source(projected_history)
        return retained_turns_compactable_source(
            run_generation_turns(
                state,
                prior_steps=prior_steps,
                history=projected_history,
            ),
            history=projected_history,
            replays_calls=self._replay_retained_calls,
        )


def _budget_continuation(
    run: RunRecord,
    *,
    step_index: StepSeq,
    projected_tokens: int,
    context_window: int,
    enabling_message_id: MessageId,
    occurred_at: OccurredAt,
) -> RunContinuation:
    command_id = derive_downstream_command_id(
        enabling_message_id, RECORD_CONTEXT_BUDGET_UNRELIEVABLE
    )
    return RunContinuation(
        context_id=run.invocation.context_id,
        run_id=run.invocation.run_id,
        attempt=required_attempt(run),
        occurred_at=occurred_at,
        command=Command(
            command_id=command_id,
            name=RECORD_CONTEXT_BUDGET_UNRELIEVABLE,
            data=RecordContextBudgetUnrelievable(
                context_id=run.invocation.context_id,
                run_id=run.invocation.run_id,
                crossing=ContextBudgetCrossing(
                    step_index=step_index,
                    projected_tokens=projected_tokens,
                    context_window=context_window,
                ),
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context:run-continuation"),
                ),
            ),
        ),
    )
