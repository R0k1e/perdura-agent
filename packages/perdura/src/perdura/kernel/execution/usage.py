"""What a Job spent, projected out of its recorded operations.

The usage a Provider reported is recorded on the model.infer operation -- in
its result when it succeeded, in its error when it failed, with the earlier
calls of the same request beside it -- and the wall clock an operation took is
stamped on the operation itself. Read projections can estimate missing costs
from the recorded usage and current prices supplied by the caller. Every
consumer — per-Run totals, prompt-cache diagnostics, per-Step ledgers and
per-Task overviews — reads it through this projection so no two answers can
disagree about what a Job consumed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Set
from dataclasses import dataclass, field

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
)
from perdura.abi.plugin.provider import (
    CostBasis,
    ModelCompletion,
    ProviderAttempt,
    ProviderErrorCode,
    ProviderModelMetadata,
    UsageMetrics,
)
from perdura.abi.plugin.provider_pricing import estimate_usage_cost
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.context.code_run_state import InferenceTurnRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.operation_history_index import (
    characters_per_token_pair,
    fold_characters_per_token,
    inference_history,
    recorded_model_id,
)
from perdura.kernel.execution.step_decision import (
    MODEL_INFER_SYSCALL,
    StepCompletionShape,
    classify_step_completion,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId, InferenceAddress, RunId, StepId
from perdura.primitive.identity_span import (
    IncrementalStateDiverged,
    cross_check_incremental_state,
)

type ModelPriceLookup = Callable[[str], ProviderModelMetadata | None]


@dataclass(frozen=True)
class ModelPrices:
    by_id: Mapping[str, ProviderModelMetadata] = field(default_factory=dict)
    subscriptions: frozenset[str] = frozenset()


@dataclass(frozen=True)
class InferenceUsageRecord:
    """One settled inference request, with the clock and identity it ran under.

    A request is one `model.infer` operation of any outcome. Its provider may
    have been called more than once: `prior_attempts` are the calls before
    the one that settled it, whose own usage is `attempt_usage`.
    """

    context_id: ContextId
    run_id: RunId
    step_id: StepId
    operation: OperationRecord
    # The recorded completion of a succeeded request; None for any other
    # outcome.
    completion: ModelCompletion | None
    # What the call that settled the request measured, or None.
    attempt_usage: UsageMetrics | None
    prior_attempts: tuple[ProviderAttempt, ...]
    # Whether a provider call settled the request: always for a success; for
    # a failure, only when the provider adapter was actually called.
    settled_by_provider_call: bool
    # Step clocks are derived and identical across a Step's operations, so they
    # can neither order nor bucket. This is the real completion instant.
    terminal_at: float

    @property
    def usage(self) -> UsageMetrics:
        """Everything the provider measured for this request, across its calls."""
        return total_usage(
            tuple(
                usage
                for usage in (
                    self.attempt_usage,
                    *(attempt.usage for attempt in self.prior_attempts),
                )
                if usage is not None
            )
        )

    @property
    def provider_calls(self) -> int:
        """How many provider calls this request actually made."""
        return len(self.prior_attempts) + int(self.settled_by_provider_call)

    @property
    def model_id(self) -> str | None:
        return recorded_model_id(self.operation)

    def spend_usages(self, resolve_price: ModelPriceLookup) -> tuple[UsageMetrics, ...]:
        """Read the cost evidence of each provider call, preserving retry costs."""
        model_id = self.model_id
        usages = tuple(attempt.usage for attempt in self.prior_attempts)
        if self.settled_by_provider_call:
            usages += (self.attempt_usage,)
        return tuple(
            price_recorded_usage(usage, model_id, resolve_price)
            if usage is not None
            else UsageMetrics()
            for usage in usages
        )


def settled_inference_usage(
    operation: OperationRecord, context_id: ContextId
) -> UsageMetrics | None:
    """The provider-measured usage of one settled `model.infer`, if it has any."""

    if operation.request.name != MODEL_INFER_SYSCALL or operation.outcome is None:
        return None
    if operation.outcome is OperationOutcome.SUCCEEDED:
        completion = _recorded_completion(operation, context_id)
        return total_usage(
            tuple(
                usage
                for usage in (
                    completion.usage,
                    *(attempt.usage for attempt in completion.prior_attempts),
                )
                if usage is not None
            )
        )
    error = operation.error
    if error is None:
        return None
    return total_usage(
        tuple(
            usage
            for usage in (
                error.usage,
                *(attempt.usage for attempt in error.prior_attempts),
            )
            if usage is not None
        )
    )


def iter_inference_usage(
    state: ContextState,
    context_id: ContextId,
    *,
    run_id: RunId | None = None,
) -> Iterator[InferenceUsageRecord]:
    """Yield every settled inference request in the Job, in recorded order.

    A failed request is yielded too: the provider billed its calls, and the
    failure recorded what they measured. `run_id` narrows the walk to that
    Task's own operations, read through the operation index.
    """
    operations = (
        state.operations.operations
        if run_id is None
        else state.operations.of_run(run_id)
    )
    for operation in operations:
        record = inference_usage_record(state, context_id, operation)
        if record is not None:
            yield record


def inference_usage_record(
    state: ContextState, context_id: ContextId, operation: OperationRecord
) -> InferenceUsageRecord | None:
    """Read the accounting facts of one settled inference operation."""
    if operation.request.name != MODEL_INFER_SYSCALL:
        return None
    if operation.run_id is None:
        raise ValueError("Recorded inference requires its actual Run")
    if operation.outcome is None:
        return None
    step_id = state.operations.origin_step_id(operation)
    if step_id is None:
        raise ValueError(
            "inference usage: recorded inference has no originating Step; "
            f"context_id={context_id!r} operation_id={operation.operation_id!r} "
            f"origin={operation.origin!r}"
        )
    completion = (
        _recorded_completion(operation, context_id)
        if operation.outcome is OperationOutcome.SUCCEEDED
        else None
    )
    error = operation.error
    if completion is not None:
        attempt_usage = completion.usage
        prior_attempts = completion.prior_attempts
        settled_by_provider_call = True
    elif error is not None:
        attempt_usage = error.usage
        prior_attempts = error.prior_attempts
        settled_by_provider_call = error.provider_called
    else:
        raise ValueError(
            "inference usage: settled inference failure has no error; "
            f"context_id={context_id!r} operation_id={operation.operation_id!r}"
        )
    return InferenceUsageRecord(
        context_id=context_id,
        run_id=operation.run_id,
        step_id=step_id,
        operation=operation,
        completion=completion,
        attempt_usage=attempt_usage,
        prior_attempts=prior_attempts,
        settled_by_provider_call=settled_by_provider_call,
        terminal_at=float(operation.terminal_clock),
    )


class RecordedInferenceCompletionInvalid(ValueError):
    """The stored successful result cannot supply provider usage."""


def _recorded_completion(
    operation: OperationRecord, context_id: ContextId
) -> ModelCompletion:
    try:
        return ModelCompletion.model_validate(operation.succeeded_result.value)
    except ValueError as error:
        raise RecordedInferenceCompletionInvalid(
            "inference usage: recorded completion is invalid; "
            f"context_id={context_id!r} operation_id={operation.operation_id!r} "
            f"error={error}"
        ) from error


def _sum_optional(values: tuple[int | None, ...]) -> int | None:
    """Sum the components that were reported, or None when none of them were.

    A missing component is excluded from the sum rather than read as zero, so
    a total is None only when every contributing record was itself None for
    that field (USAGE-AUTH-005).
    """
    present = tuple(value for value in values if value is not None)
    if not present:
        return None
    return sum(present)


def total_usage(records: tuple[UsageMetrics, ...]) -> UsageMetrics:
    """Sum usage, keeping a cost only while every contribution shares a basis.

    A price-table charge and a local estimate answer different questions. Summed
    blindly they would read as one authoritative number, so a mixed total
    reports its tokens and withholds the cost.
    """
    if not records:
        return UsageMetrics()
    bases = {
        record.cost_basis
        for record in records
        if record.cost_basis is not CostBasis.NONE
    }
    unified_basis = bases.pop() if len(bases) == 1 else CostBasis.NONE
    priced = unified_basis is not CostBasis.NONE
    return UsageMetrics(
        input_tokens=_sum_optional(tuple(record.input_tokens for record in records)),
        cached_input_tokens=_sum_optional(
            tuple(record.cached_input_tokens for record in records)
        ),
        cache_write_input_tokens=_sum_optional(
            tuple(record.cache_write_input_tokens for record in records)
        ),
        output_tokens=_sum_optional(tuple(record.output_tokens for record in records)),
        total_tokens=_sum_optional(tuple(record.total_tokens for record in records)),
        reasoning_tokens=_sum_optional(
            tuple(record.reasoning_tokens for record in records)
        ),
        total_cost=(sum(record.total_cost for record in records) if priced else 0.0),
        cost_basis=unified_basis,
    )


def run_inference_usage(
    state: ContextState,
    context_id: ContextId,
    run_id: RunId,
) -> UsageMetrics:
    """Sum every inference one Task recorded, over all of its Steps."""
    return run_inference_totals(state, context_id, run_id).usage


@dataclass(frozen=True)
class InferenceTotals:
    """Usage, provider-call count, and settled-step count for one grain.

    ``run_inference_totals`` fills this for one Task: ``request_count`` is
    every provider call that Task's settled inference requests actually made,
    including calls that failed or were retried, and ``step_count`` is that
    Task's settled Steps of every outcome. ``context_inference_totals`` fills the
    same bag for everything the Job asked a provider: each Step's request, each
    turn of an Inference and each Run naming.
    """

    usage: UsageMetrics
    request_count: int
    step_count: int
    deviation_counts: dict[str, int] = field(default_factory=dict)


def _inference_totals(
    records: tuple[InferenceUsageRecord, ...],
    steps: tuple[StepProjection, ...],
    # What each provider call made outside a Step measured, or None.
    other_calls: tuple[UsageMetrics | None, ...] = (),
) -> InferenceTotals:
    deviations: dict[str, int] = {}
    for record in records:
        causes = [
            attempt.cause or attempt.code.value for attempt in record.prior_attempts
        ]
        if record.completion is not None:
            shape = classify_step_completion(record.completion, mode=StepMode.NORMAL)
            if shape is not StepCompletionShape.EXECUTE:
                causes.append(shape.value)
        elif record.operation.error is not None:
            error = record.operation.error
            shape = (
                error.details.get("completion_shape")
                if isinstance(error.details, dict)
                else None
            )
            causes.append(shape if isinstance(shape, str) else str(error.code))
        for cause in causes:
            deviations[cause] = deviations.get(cause, 0) + 1
    return InferenceTotals(
        deviation_counts=deviations,
        usage=total_usage(
            (
                *(record.usage for record in records),
                *(usage for usage in other_calls if usage is not None),
            )
        ),
        request_count=sum(record.provider_calls for record in records)
        + len(other_calls),
        step_count=sum(1 for step in steps if step.terminal is not None),
    )


def run_inference_totals(
    state: ContextState,
    context_id: ContextId,
    run_id: RunId,
) -> InferenceTotals:
    """Read one Task's usage, provider calls, and settled Steps."""
    return _inference_totals(
        tuple(iter_inference_usage(state, context_id, run_id=run_id)),
        state.steps_of(run_id),
    )


def context_inference_totals(
    state: ContextState,
    context_id: ContextId,
) -> InferenceTotals:
    """Read the Job's usage, provider calls, and settled Steps.

    It counts the calls ``job_spend`` counts, so both state the same tokens.
    """
    return _inference_totals(
        tuple(iter_inference_usage(state, context_id)),
        state.steps,
        (
            *(usage for turn in state.code_runs.turns for usage in turn.usages),
            *(entry.record.usage for entry in state.run_names),
        ),
    )


@dataclass(frozen=True)
class JobSpend:
    """What one Job spent: its tokens and one cost that states its basis.

    `total_cost` is None exactly when `cost_basis` is NONE: some request
    carried no price, so any sum would be a partial one.
    """

    usage: UsageMetrics
    total_cost: float | None
    cost_basis: CostBasis
    includes_subscription: bool = False


def job_spend(
    state: ContextState,
    context_id: ContextId,
    *,
    resolve_price: ModelPriceLookup = lambda _model_id: None,
    subscriptions: Set[str] = frozenset(),
) -> JobSpend:
    """Sum every inference the Job recorded, and say what its cost rests on.

    Every request that reached a provider, and every Run naming inference,
    must have a recorded cost or enough evidence to estimate it. A single
    unpriced request makes the cost unknown. A total that includes an estimate
    is an estimate. Requests that never reached a provider are skipped.
    """

    records = tuple(iter_inference_usage(state, context_id))
    requests = (
        tuple(
            usage for record in records for usage in record.spend_usages(resolve_price)
        )
        + tuple(
            usage
            for turn in state.code_runs.turns
            for usage in turn_spend_usages(turn, resolve_price)
        )
        + run_naming_spend_usages(state, resolve_price)
    )
    includes_subscription = (
        any(
            record.provider_calls and record.model_id in subscriptions
            for record in records
        )
        or any(turn.model_id in subscriptions for turn in state.code_runs.turns)
        or run_naming_uses_subscription(state, subscriptions)
    )
    return summarize_spend(requests, includes_subscription=includes_subscription)


def turn_spend_usages(
    turn: InferenceTurnRecord, resolve_price: ModelPriceLookup
) -> tuple[UsageMetrics, ...]:
    """The cost evidence of each provider call one Inference turn made."""

    return tuple(
        UsageMetrics()
        if usage is None
        else price_recorded_usage(usage, turn.model_id, resolve_price)
        for usage in turn.usages
    )


def turn_duration_ms(turn: InferenceTurnRecord) -> int | None:
    if turn.requested_at is None:
        return None
    return max(0, round((turn.completed_at - turn.requested_at) * 1000))


def run_naming_uses_subscription(
    state: ContextState, subscriptions: Set[str], *, run_id: RunId | None = None
) -> bool:
    return any(
        entry.record.usage is not None
        and entry.record.model_id in subscriptions
        and (run_id is None or entry.run_id == run_id)
        for entry in state.run_names
    )


def run_naming_spend_usages(
    state: ContextState,
    resolve_price: ModelPriceLookup,
    *,
    run_id: RunId | None = None,
) -> tuple[UsageMetrics, ...]:
    return tuple(
        price_recorded_usage(entry.record.usage, entry.record.model_id, resolve_price)
        for entry in state.run_names
        if entry.record.usage is not None and (run_id is None or entry.run_id == run_id)
    )


def price_recorded_usage(
    usage: UsageMetrics, model_id: str | None, resolve_price: ModelPriceLookup
) -> UsageMetrics:
    """Estimate missing cost from the current price of the recorded model."""
    if usage.cost_basis is not CostBasis.NONE or model_id is None:
        return usage
    model = resolve_price(model_id)
    if model is None:
        return usage
    # Use the ordinary input rate when the adapter reported total input
    # and output but gave no breakdown of cached input.
    priced_usage = (
        usage
        if usage.cached_input_tokens is not None
        else usage.model_copy(update={"cached_input_tokens": 0})
    )
    estimate = estimate_usage_cost(priced_usage, model)
    return usage.model_copy(
        update={
            "total_cost": estimate.total_cost,
            "cost_basis": estimate.cost_basis,
        }
    )


def summarize_spend(
    requests: tuple[UsageMetrics, ...], *, includes_subscription: bool = False
) -> JobSpend:
    """Sum cost only when every provider call is priced.

    Without any call nothing was measured, so the cost is unknown, not zero.
    """
    tokens = total_usage(requests)
    bases = {request.cost_basis for request in requests}
    if not requests or CostBasis.NONE in bases:
        return JobSpend(usage=tokens, total_cost=None, cost_basis=CostBasis.NONE)
    return JobSpend(
        usage=tokens,
        total_cost=sum(request.total_cost for request in requests),
        includes_subscription=includes_subscription,
        cost_basis=(
            CostBasis.ESTIMATED
            if CostBasis.ESTIMATED in bases
            else CostBasis.PRICE_TABLE
        ),
    )


def most_recent_measured_input_tokens(
    state: ContextState,
    model_id: str,
) -> int | None:
    """The provider-reported ``input_tokens`` of the conversation's latest Step.

    Reads the newest Step of the conversation whose inference recorded a
    non-``None`` ``input_tokens``, through the Operation authority's own
    decision lookup, and answers it only when `model_id` measured it: a
    prompt measured by another model is no anchor for this one. ``None``
    when no Step has recorded one yet, when a provider never reports usage,
    or after a model change, which the compaction decision reads as "no
    measured input available", never as zero
    (``perdura-abi/src/perdura/abi/plugin/provider.py`` UsageMetrics docstring).
    """

    history = inference_history(state)
    if history.readable:
        measured = history.measured_input_tokens(model_id)
        if cross_check_incremental_state():
            _require_same_answer(
                measured,
                _walked_measured_input_tokens(state, model_id),
                "most_recent_measured_input_tokens",
            )
        return measured
    return _walked_measured_input_tokens(state, model_id)


def _walked_measured_input_tokens(
    state: ContextState,
    model_id: str,
) -> int | None:
    """The whole-history walk the carried fold answers for, and its oracle."""

    for step in reversed(state.steps):
        operation = state.operations.decision_of(step.step_id)
        if operation is None or operation.outcome is not OperationOutcome.SUCCEEDED:
            continue
        completion = ModelCompletion.model_validate(operation.succeeded_result.value)
        if completion.usage.input_tokens is not None:
            return (
                completion.usage.input_tokens
                if recorded_model_id(operation) == model_id
                else None
            )
    return None


def most_recent_step_context_overflow(state: ContextState) -> bool:
    """Whether the conversation's latest Step failed on a provider CONTEXT_OVERFLOW.

    Reads the same recorded decision operation ``most_recent_measured_input_tokens``
    does, but for the failed case: ``RecordSyscallFailure`` persists the exact
    ``SyscallError`` a rejected ``model.infer`` carried
    (``perdura.app.recorded_step_decision``), whose ``code`` is the provider's own
    ``ProviderErrorCode`` value when the failure came from a Provider rejection
    (``perdura.infra.runtime.execution.step_decision_provider._provider_error``).
    This is how a context-overflow rejection's classification reaches the
    continuation builder without a new field on ``StepError``
    (PROVIDER-OVERFLOW-002).
    """

    if not state.steps:
        return False
    latest_step = state.steps[-1]
    operation = state.operations.decision_of(latest_step.step_id)
    if operation is None or operation.outcome is not OperationOutcome.FAILED:
        return False
    error = operation.error
    return error is not None and error.code == ProviderErrorCode.CONTEXT_OVERFLOW.value


@dataclass(frozen=True)
class CharactersPerTokenRatio:
    """One characters-per-token figure, with its own provenance stated.

    ``is_bootstrap`` distinguishes a Job that has recorded no usable pair yet
    from one whose real ratio happens to equal the bootstrap constant, per
    TOKEN-RATIO-002's requirement that the two cases be told apart by
    provenance rather than by value.
    """

    value: float
    is_bootstrap: bool


# A conservative English-text average, used only until a Job has recorded its
# own (provider, model) evidence. Not a claim about any one tokenizer.
BOOTSTRAP_CHARACTERS_PER_TOKEN: float = 4.0


def characters_per_token_ratio(
    state: ContextState,
    context_id: ContextId,
    *,
    model_id: str,
) -> CharactersPerTokenRatio:
    """The running characters-per-token ratio this Job has recorded for ``model_id``.

    Folded as an exponential moving average over every recorded
    (prompt characters, input_tokens) pair `iter_inference_usage` yields for an
    inference that used this exact ``model_id``. A configured ``model_id``
    already names exactly one provider (``ProviderModelConfig`` binds one
    ``model_id`` to one provider), so ``model_id`` alone is the
    ``(provider_name, model_name)`` identity this ratio is keyed by. Adds no
    persisted partition: the fold is held beside the state value and carried
    through each change (TOKEN-RATIO-001). Falls back to
    `BOOTSTRAP_CHARACTERS_PER_TOKEN` when no such pair exists yet
    (TOKEN-RATIO-002).
    """

    history = inference_history(state)
    if not history.readable:
        return _walked_characters_per_token_ratio(state, context_id, model_id=model_id)
    ratio = history.ratio(model_id)
    answer = (
        CharactersPerTokenRatio(value=BOOTSTRAP_CHARACTERS_PER_TOKEN, is_bootstrap=True)
        if ratio is None
        else CharactersPerTokenRatio(value=ratio, is_bootstrap=False)
    )
    if cross_check_incremental_state():
        _require_same_answer(
            answer,
            _walked_characters_per_token_ratio(state, context_id, model_id=model_id),
            "characters_per_token_ratio",
        )
    return answer


def _walked_characters_per_token_ratio(
    state: ContextState,
    context_id: ContextId,
    *,
    model_id: str,
) -> CharactersPerTokenRatio:
    """The whole-history walk the carried fold answers for, and its oracle."""

    ratio: float | None = None
    for record in iter_inference_usage(state, context_id):
        if recorded_model_id(record.operation) != model_id:
            continue
        prompt = state.step_prompts.get(record.step_id)
        # The call that settled the request measured this Step's prompt;
        # earlier calls of the same request measured the same prompt again.
        pair = characters_per_token_pair(
            record.attempt_usage,
            None if prompt is None else prompt.sizes.provider_messages.characters,
        )
        if pair is None:
            continue
        ratio = fold_characters_per_token(ratio, pair)
    if ratio is None:
        return CharactersPerTokenRatio(
            value=BOOTSTRAP_CHARACTERS_PER_TOKEN,
            is_bootstrap=True,
        )
    return CharactersPerTokenRatio(value=ratio, is_bootstrap=False)


def _require_same_answer(carried: object, walked: object, reader: str) -> None:
    if carried != walked:
        raise IncrementalStateDiverged(
            f"{reader}: the carried answer differs from the whole-history walk; "
            f"carried={carried!r} walked={walked!r}"
        )


def operation_duration_ms(operation: OperationRecord) -> int | None:
    """Return how long one operation took, or None while it has not settled.

    Syscall Messages are stamped with the host clock, so this is a real
    duration. Step lifecycle clocks are derived and cannot supply one.
    """
    if operation.terminal_at is None:
        return None
    return max(0, round((operation.terminal_at - operation.requested_at) * 1000))


def step_inference_ms(state: ContextState, step_id: StepId) -> int | None:
    """Return how long one Step's inference took, or None when unmeasured."""
    operation = state.operations.decision_of(step_id)
    if operation is None:
        return None
    return operation_duration_ms(operation)


def step_execution_ms(step: StepProjection) -> int | None:
    """Return the measured duration of one Step's code block, if recorded."""
    execution = step.execution
    if execution is None:
        return None
    return round(execution.execution_ms)


def run_compute_ms(state: ContextState, run_id: InferenceAddress | RunId) -> int | None:
    """Return the time one Task spent inferring and executing.

    CodeRuns that ran side by side each count in full. None means nothing of
    the Task measured anything, which differs from measuring zero.
    """
    admission = state.code_runs.inference_for_public_id(run_id)
    if admission is None:
        turns = state.code_runs.turns_of(run_id)
        records = state.code_runs.records_of(run_id)
        historical_run_id = RunId(str(run_id))
    else:
        turns = state.code_runs.turns_for_inference(admission.origin.operation_id)
        records = state.code_runs.records_for_inference(admission.origin.operation_id)
        historical_run_id = admission.origin.run_id
    native = (
        *(turn_duration_ms(turn) for turn in turns),
        *(
            round((record.settled_at - record.started_at) * 1000)
            for record in records
            if record.started_at is not None and record.settled_at is not None
        ),
    )
    historical_steps = (
        ()
        if historical_run_id is None
        or (admission is not None and state.run_position(historical_run_id) is None)
        else state.steps_of(historical_run_id)
    )
    measured = tuple(duration for duration in native if duration is not None) + tuple(
        duration
        for step in historical_steps
        for duration in (
            step_inference_ms(state, step.step_id),
            step_execution_ms(step),
        )
        if duration is not None
    )
    if not measured:
        return None
    return sum(measured)


def recorded_tool_calls(
    state: ContextState,
    *,
    run_id: RunId | None = None,
) -> tuple[ToolCallRecord, ...]:
    """Every Tool call recorded by one Task's Steps, or by the whole Job."""
    steps = state.steps if run_id is None else state.steps_of(run_id)
    return tuple(
        tool_call
        for step in steps
        for tool_call in (() if step.execution is None else step.execution.tool_calls)
    )


__all__ = [
    "BOOTSTRAP_CHARACTERS_PER_TOKEN",
    "CharactersPerTokenRatio",
    "InferenceTotals",
    "InferenceUsageRecord",
    "JobSpend",
    "ModelPriceLookup",
    "ModelPrices",
    "RecordedInferenceCompletionInvalid",
    "characters_per_token_ratio",
    "context_inference_totals",
    "inference_usage_record",
    "iter_inference_usage",
    "job_spend",
    "most_recent_measured_input_tokens",
    "most_recent_step_context_overflow",
    "operation_duration_ms",
    "price_recorded_usage",
    "recorded_tool_calls",
    "run_compute_ms",
    "run_inference_totals",
    "run_inference_usage",
    "run_naming_spend_usages",
    "run_naming_uses_subscription",
    "settled_inference_usage",
    "step_execution_ms",
    "step_inference_ms",
    "summarize_spend",
    "total_usage",
    "turn_duration_ms",
    "turn_spend_usages",
]
