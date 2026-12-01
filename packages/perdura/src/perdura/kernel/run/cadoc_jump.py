"""CADOC waiting-versus-reconstruction crossing for a jumping window.

Yao, Zhou, Xu, 2026, arXiv 2609.37012. Commit when ``W + wr G ≥ Q``.
``RetainedTurnWindow.advance`` still answers only the ceiling span;
this predicate is the other ordinary reason a caller uses ``jump_to_bound``.
"""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.usage import settled_inference_usage
from perdura.kernel.run.projections import StepProjection
from pydantic import BaseModel, ConfigDict, Field

CACHE_READ_WEIGHT = 0.1


class MeasuredStepUsage(BaseModel):
    """One Step's provider-reported prompt size for a CADOC cycle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_index: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)


def should_jump(
    samples: Sequence[MeasuredStepUsage],
    *,
    cycle_start_index: int,
    bound: int,
    wr: float = CACHE_READ_WEIGHT,
) -> bool:
    """Whether this cycle's measured series has reached the CADOC crossing.

    ``samples`` are this Run's measured Steps. Only those at or after
    ``cycle_start_index`` count. ``bound`` is the hot tail ``h``. A series
    shorter than ``h + 1`` measured Steps, or one that never reports
    ``cached_input_tokens``, does not jump. ``G`` must be positive: there
    is pending shortening only then.
    """

    if bound < 1:
        return False
    ordered = tuple(
        sample
        for sample in sorted(samples, key=lambda item: item.step_index)
        if sample.step_index >= cycle_start_index
    )
    if len(ordered) < bound + 1:
        return False
    if all(sample.cached_input_tokens is None for sample in ordered):
        return False
    origin = ordered[0]
    waiting = 0.0
    for index in range(bound, len(ordered)):
        current = ordered[index]
        hot = ordered[index - bound]
        previous = ordered[index - 1]
        growth = max(0, hot.input_tokens - origin.input_tokens)
        shared = _shared_suffix_tokens(origin, hot, previous, current)
        reconstruction = (1.0 - wr) * shared
        if growth > 0 and waiting + wr * growth >= reconstruction:
            return True
        waiting += wr * growth
    return False


def _shared_suffix_tokens(
    origin: MeasuredStepUsage,
    hot: MeasuredStepUsage,
    previous: MeasuredStepUsage,
    current: MeasuredStepUsage,
) -> int:
    """H: cached suffix after the pending block, up to the cache frontier."""

    prompt_hot = max(0, previous.input_tokens - hot.input_tokens)
    origin_cached = origin.cached_input_tokens
    current_cached = current.cached_input_tokens
    if origin_cached is None or current_cached is None:
        return 0
    cached_hot = max(0, current_cached - origin_cached)
    return min(prompt_hot, cached_hot)


def ordinary_jump_window(
    state: ContextState,
    *,
    current_window: RetainedTurnWindow,
    next_index: int,
    prior_steps: tuple[StepProjection, ...],
) -> RetainedTurnWindow:
    """The next window: CADOC crossing or ceiling span, else unchanged."""

    span_window = current_window.advance(next_index)
    bound = current_window.bound or 0
    tail = prior_steps[-(bound + 1) :] if bound else ()
    tail_samples = measured_usage_samples(state, steps=tail)
    # No cached suffix in the hot tail: CADOC cannot cross. Skip the rest of
    # the cycle so one Step does not read the whole history (STEP-WALK-001).
    if all(sample.cached_input_tokens is None for sample in tail_samples):
        return span_window
    cycle_start = cycle_start_index(prior_steps, current_window.floor)
    if should_jump(tail_samples, cycle_start_index=cycle_start, bound=bound):
        return current_window.jump_to_bound(next_index)
    if should_jump(
        measured_usage_samples(state, steps=prior_steps),
        cycle_start_index=cycle_start,
        bound=bound,
    ):
        return current_window.jump_to_bound(next_index)
    return span_window


def cycle_start_index(
    prior_steps: tuple[StepProjection, ...],
    floor: int | None,
) -> int:
    """The first Step that recorded the standing floor, else the floor itself."""

    standing = 0 if floor is None else floor
    for step in prior_steps:
        window = step.retained_turn_window
        if window is not None and window.floor == standing:
            return int(step.seq)
    return standing


def measured_usage_samples(
    state: ContextState,
    *,
    steps: tuple[StepProjection, ...],
) -> tuple[MeasuredStepUsage, ...]:
    """Provider-reported prompt sizes for `steps`, skipping unmeasured ones."""

    samples: list[MeasuredStepUsage] = []
    for step in steps:
        for operation in state.operations.submitted_by_step(step.step_id):
            if operation.request.name != MODEL_INFER_SYSCALL:
                continue
            usage = settled_inference_usage(operation, state.record.context_id)
            if usage is None or usage.input_tokens is None:
                continue
            samples.append(
                MeasuredStepUsage(
                    step_index=int(step.seq),
                    input_tokens=usage.input_tokens,
                    cached_input_tokens=usage.cached_input_tokens,
                )
            )
    return tuple(samples)
