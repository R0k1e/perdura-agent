"""Dashboard inference usage derivation.

Tokens, cost, and prompt-cache effectiveness are answers to different
questions about the same recorded inferences, so one pass produces them all.
"""

from __future__ import annotations

import datetime
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.observability import (
    UsageHistoryBucketView,
    UsageModelRowView,
    UsageStepModeView,
    UsageSummaryView,
    UsageUnstablePrefixRowView,
    UsageView,
)
from perdura.abi.plugin.provider import UsageMetrics
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import (
    ModelPriceLookup,
    iter_inference_usage,
    run_naming_spend_usages,
    run_naming_uses_subscription,
    summarize_spend,
    total_usage,
)
from perdura.primitive.identities import ContextId, RunId

type ModelIdentityResolver = Callable[[str], tuple[str, str]]


class ContextHistoryPort(Protocol):
    """Exact MessageLog-derived state needed by usage diagnostics."""

    def context_ids(self) -> tuple[ContextId, ...]: ...

    async def snapshot(self, context_id: ContextId) -> ContextState: ...


@dataclass(frozen=True)
class InferenceObservation:
    context_id: ContextId
    run_id: RunId
    step_seq: int
    step_mode: StepMode
    reported_usage: UsageMetrics
    timestamp: float
    provider: str
    model_name: str
    stable_prefix_fingerprint: str
    input_tokens: int
    cached_input_tokens: int
    cache_write_input_tokens: int
    output_tokens: int
    spend_usages: tuple[UsageMetrics, ...]
    includes_subscription: bool = False

    @property
    def uncached_input_tokens(self) -> int:
        return self.input_tokens - self.cached_input_tokens

    @property
    def cache_hit_rate(self) -> float:
        if self.input_tokens == 0:
            return 0.0
        return self.cached_input_tokens / self.input_tokens

    @property
    def cache_realized_hit(self) -> bool:
        return self.cached_input_tokens > 0

    @property
    def usage(self) -> UsageMetrics:
        return UsageMetrics(
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_input_tokens,
            cache_write_input_tokens=self.cache_write_input_tokens,
            output_tokens=self.output_tokens,
            total_tokens=self.input_tokens + self.output_tokens,
        )


async def build_usage_view(
    runtime: ContextHistoryPort,
    resolve_model_identity: ModelIdentityResolver,
    *,
    unstable_prefix_limit: int,
    resolve_price: ModelPriceLookup = lambda _model_id: None,
    subscriptions: frozenset[str] = frozenset(),
    context_id: ContextId | None = None,
    run_id: RunId | None = None,
) -> UsageView:
    """Derive every prompt-cache view from one pass over the recorded usage.

    The four views answer different questions about the same observations, so
    loading them once is both cheaper and the only way they are guaranteed to
    describe the same instant.
    """
    (
        entries,
        naming,
        requests,
        includes_subscription,
    ) = await _load_inference_observations(
        runtime,
        resolve_model_identity,
        resolve_price,
        subscriptions,
        context_id=context_id,
        run_id=run_id,
    )
    return UsageView(
        summary=_build_usage_summary_view(
            entries, naming, requests, includes_subscription
        ),
        history=tuple(_build_usage_history_views(entries)),
        by_model=tuple(_build_usage_by_model_views(entries)),
        by_step_mode=_build_usage_step_mode_views(entries),
        unstable_prefixes=tuple(
            _build_usage_unstable_prefix_views(
                entries,
                limit=unstable_prefix_limit,
            )
        ),
    )


def _build_usage_step_mode_views(
    entries: list[InferenceObservation],
) -> tuple[UsageStepModeView, ...]:
    groups: dict[StepMode, list[UsageMetrics]] = defaultdict(list)
    for entry in entries:
        groups[entry.step_mode].append(entry.reported_usage)
    return tuple(
        UsageStepModeView(
            mode=mode,
            inference_count=len(groups[mode]),
            cache_hit_rate=_reported_cache_rate(
                tuple(
                    (usage.input_tokens, usage.cached_input_tokens)
                    for usage in groups[mode]
                )
            ),
            cache_write_rate=_reported_cache_rate(
                tuple(
                    (usage.input_tokens, usage.cache_write_input_tokens)
                    for usage in groups[mode]
                )
            ),
        )
        for mode in StepMode
        if mode in groups
    )


def _reported_cache_rate(
    counts: tuple[tuple[int | None, int | None], ...],
) -> float | None:
    # Use identical observations for the numerator and denominator.
    paired = tuple(
        (inputs, cached)
        for inputs, cached in counts
        if inputs is not None and cached is not None
    )
    inputs = sum(inputs for inputs, _ in paired)
    return sum(cached for _, cached in paired) / inputs if inputs else None


def _build_usage_summary_view(
    entries: list[InferenceObservation],
    naming: tuple[UsageMetrics, ...],
    requests: tuple[UsageMetrics, ...],
    includes_subscription: bool,
) -> UsageSummaryView:
    # Every contributing InferenceObservation already reports concrete ints
    # (never None; see _load_inference_observations), so a None component
    # here only arises from total_usage(()) on zero entries -- display that
    # display aggregate as 0 rather than widen this read-only view's fields.
    # A Run's naming inference is spend but no Step: it counts in the token
    # and cost totals, not in the Step count or the Steps' cache-hit rate.
    step_totals = total_usage(tuple(item.usage for item in entries))
    totals = total_usage((step_totals, *naming))
    spend = summarize_spend(requests, includes_subscription=includes_subscription)
    return UsageSummaryView(
        step_count=len(entries),
        realized_hit_step_count=sum(1 for item in entries if item.cache_realized_hit),
        total_input_tokens=totals.input_tokens or 0,
        total_cached_input_tokens=totals.cached_input_tokens or 0,
        total_cache_write_input_tokens=totals.cache_write_input_tokens or 0,
        total_uncached_input_tokens=totals.uncached_input_tokens or 0,
        total_output_tokens=totals.output_tokens or 0,
        cache_hit_rate=_cache_hit_rate(step_totals),
        total_cost=spend.total_cost or 0.0,
        cost_basis=spend.cost_basis,
        includes_subscription=spend.includes_subscription,
    )


def _cache_hit_rate(totals: UsageMetrics) -> float:
    if not totals.input_tokens:
        return 0.0
    return (totals.cached_input_tokens or 0) / totals.input_tokens


def _build_usage_history_views(
    entries: list[InferenceObservation],
) -> list[UsageHistoryBucketView]:
    now_utc = datetime.datetime.now(datetime.UTC)
    bucket_minutes = 5
    max_buckets = 12
    bucket_delta = datetime.timedelta(minutes=bucket_minutes)
    latest_bucket_minute = (now_utc.minute // bucket_minutes) * bucket_minutes
    latest_bucket = now_utc.replace(
        minute=latest_bucket_minute,
        second=0,
        microsecond=0,
    )
    bucket_starts = [
        latest_bucket - bucket_delta * index for index in range(max_buckets - 1, -1, -1)
    ]
    buckets: dict[str, dict[str, int]] = {
        render_iso_timestamp(bucket.timestamp(), timezone_name="UTC"): {
            "step_count": 0,
            "realized_hit_step_count": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "uncached_input_tokens": 0,
            "output_tokens": 0,
        }
        for bucket in bucket_starts
    }
    cutoff = bucket_starts[0]
    for observation in entries:
        step_timestamp = datetime.datetime.fromtimestamp(
            observation.timestamp,
            tz=datetime.UTC,
        )
        if step_timestamp < cutoff:
            continue
        bucket_minute = (step_timestamp.minute // bucket_minutes) * bucket_minutes
        bucket_key = render_iso_timestamp(
            step_timestamp.replace(
                minute=bucket_minute,
                second=0,
                microsecond=0,
            ).timestamp(),
            timezone_name="UTC",
        )
        bucket = buckets.get(bucket_key)
        if bucket is None:
            continue
        bucket["step_count"] += 1
        bucket["realized_hit_step_count"] += 1 if observation.cache_realized_hit else 0
        bucket["input_tokens"] += observation.input_tokens
        bucket["cached_input_tokens"] += observation.cached_input_tokens
        bucket["cache_write_input_tokens"] += observation.cache_write_input_tokens
        bucket["uncached_input_tokens"] += observation.uncached_input_tokens
        bucket["output_tokens"] += observation.output_tokens
    return [
        UsageHistoryBucketView(
            bucket_start=bucket_start,
            step_count=data["step_count"],
            realized_hit_step_count=data["realized_hit_step_count"],
            input_tokens=data["input_tokens"],
            cached_input_tokens=data["cached_input_tokens"],
            cache_write_input_tokens=data["cache_write_input_tokens"],
            uncached_input_tokens=data["uncached_input_tokens"],
            output_tokens=data["output_tokens"],
            cache_hit_rate=(
                data["cached_input_tokens"] / data["input_tokens"]
                if data["input_tokens"] > 0
                else 0.0
            ),
        )
        for bucket_start, data in buckets.items()
    ]


def _build_usage_by_model_views(
    entries: list[InferenceObservation],
) -> list[UsageModelRowView]:
    groups: dict[tuple[str, str], list[InferenceObservation]] = defaultdict(list)
    for observation in entries:
        groups[(observation.provider, observation.model_name)].append(observation)
    rows = [
        _model_row(provider, model_name, observations)
        for (provider, model_name), observations in groups.items()
    ]
    return sorted(
        rows,
        key=lambda row: (row.total_input_tokens, row.step_count),
        reverse=True,
    )


def _model_row(
    provider: str,
    model_name: str,
    observations: list[InferenceObservation],
) -> UsageModelRowView:
    totals = total_usage(tuple(item.usage for item in observations))
    spend = summarize_spend(
        tuple(usage for item in observations for usage in item.spend_usages),
        includes_subscription=any(item.includes_subscription for item in observations),
    )
    return UsageModelRowView(
        provider=provider,
        model_name=model_name,
        step_count=len(observations),
        realized_hit_step_count=sum(
            1 for item in observations if item.cache_realized_hit
        ),
        total_input_tokens=totals.input_tokens or 0,
        total_cached_input_tokens=totals.cached_input_tokens or 0,
        total_cache_write_input_tokens=totals.cache_write_input_tokens or 0,
        cache_hit_rate=_cache_hit_rate(totals),
        total_cost=spend.total_cost or 0.0,
        cost_basis=spend.cost_basis,
        includes_subscription=spend.includes_subscription,
    )


def _build_usage_unstable_prefix_views(
    entries: list[InferenceObservation],
    *,
    limit: int = 20,
) -> list[UsageUnstablePrefixRowView]:
    groups: dict[tuple[ContextId, RunId], list[InferenceObservation]] = defaultdict(
        list
    )
    run_info: dict[tuple[ContextId, RunId], tuple[str, str]] = {}
    for observation in entries:
        key = (observation.context_id, observation.run_id)
        groups[key].append(observation)
        run_info[key] = (
            observation.provider,
            observation.model_name,
        )
    rows: list[UsageUnstablePrefixRowView] = []
    for (context_id, run_id), observations in groups.items():
        provider, model_name = run_info[(context_id, run_id)]
        stable_prefix_fingerprint_count = len(
            {observation.stable_prefix_fingerprint for observation in observations}
        )
        realized_hit_step_count = sum(
            1 for observation in observations if observation.cache_realized_hit
        )
        total_input_tokens = sum(
            observation.input_tokens for observation in observations
        )
        total_cached_input_tokens = sum(
            observation.cached_input_tokens for observation in observations
        )
        rows.append(
            UsageUnstablePrefixRowView(
                context_id=context_id,
                run_id=run_id,
                provider=provider,
                model_name=model_name,
                stable_prefix_fingerprint_count=stable_prefix_fingerprint_count,
                realized_hit_step_count=realized_hit_step_count,
                cache_hit_rate=(
                    total_cached_input_tokens / total_input_tokens
                    if total_input_tokens > 0
                    else 0.0
                ),
            )
        )
    return sorted(
        rows,
        key=lambda row: (
            row.stable_prefix_fingerprint_count,
            row.realized_hit_step_count,
        ),
        reverse=True,
    )[: max(limit, 1)]


async def _load_inference_observations(
    runtime: ContextHistoryPort,
    resolve_model_identity: ModelIdentityResolver,
    resolve_price: ModelPriceLookup,
    subscriptions: frozenset[str],
    *,
    context_id: ContextId | None = None,
    run_id: RunId | None = None,
) -> tuple[
    list[InferenceObservation], tuple[UsageMetrics, ...], tuple[UsageMetrics, ...], bool
]:
    """Every Step inference, and every Run naming inference, in one read.

    A naming inference is spend but no Step, so it is returned beside the
    Step observations rather than as one.
    """
    observations: list[InferenceObservation] = []
    naming: list[UsageMetrics] = []
    requests: list[UsageMetrics] = []
    includes_subscription = False
    selected_context_ids = (
        (context_id,) if context_id is not None else runtime.context_ids()
    )
    for selected_context_id in selected_context_ids:
        state = await runtime.snapshot(selected_context_id)
        # Index the Steps once. Resolving them inside the loop scans the whole
        # collection per operation, which makes the pass grow with Steps times
        # operations rather than with operations alone.
        step_index = {step.step_id: step for step in state.steps}
        naming.extend(run_naming_spend_usages(state, resolve_price, run_id=run_id))
        includes_subscription |= run_naming_uses_subscription(
            state, subscriptions, run_id=run_id
        )
        for record in iter_inference_usage(state, selected_context_id, run_id=run_id):
            spend_usages = record.spend_usages(resolve_price)
            requests.extend(spend_usages)
            subscription = bool(spend_usages) and record.model_id in subscriptions
            includes_subscription |= subscription
            operation = record.operation
            arguments = operation.request.arguments
            if not isinstance(arguments, dict):
                raise ValueError(
                    "inference usage: model.infer arguments must be an object; "
                    f"context_id={selected_context_id!r} "
                    f"operation_id={operation.operation_id!r}"
                )
            try:
                driver = LlmDriverSpec.model_validate(arguments.get("driver"))
            except ValueError as error:
                raise ValueError(
                    "inference usage: recorded driver is invalid; "
                    f"context_id={selected_context_id!r} "
                    f"operation_id={operation.operation_id!r} error={error}"
                ) from error
            operation_step_id = state.operations.origin_step_id(operation)
            if operation_step_id is None:
                continue
            # The cache prefix is one of the closed facts the Step's own
            # `context.step_prompt` record carries, so this series reads it
            # without touching the prompt itself.
            prompt = state.step_prompts.get(operation_step_id)
            if prompt is None:
                continue
            step = step_index.get(operation_step_id)
            if step is None:
                raise ValueError(
                    "inference usage: model.infer operation references an unknown "
                    f"Step; context_id={selected_context_id!r} "
                    f"operation_id={operation.operation_id!r} "
                    f"step_id={operation_step_id!r}"
                )
            provider, model_name = resolve_model_identity(str(driver.model_id))
            usage = record.usage
            observations.append(
                InferenceObservation(
                    context_id=selected_context_id,
                    run_id=record.run_id,
                    step_seq=int(step.seq),
                    step_mode=step.mode,
                    reported_usage=usage,
                    timestamp=record.terminal_at,
                    provider=provider,
                    model_name=model_name,
                    stable_prefix_fingerprint=(
                        ""
                        if prompt.cache_prefix is None
                        else prompt.cache_prefix.directive.fingerprint
                    ),
                    # This Dashboard view is a display aggregate, not the
                    # canonical usage record: `UsageMetrics` on the recorded
                    # completion stays the honest None;
                    # a count this adapter did not collect displays as 0 here
                    # rather than widening every summary/history/model-row
                    # field in this read-only projection to Optional.
                    input_tokens=usage.input_tokens or 0,
                    cached_input_tokens=usage.cached_input_tokens or 0,
                    cache_write_input_tokens=usage.cache_write_input_tokens or 0,
                    output_tokens=usage.output_tokens or 0,
                    spend_usages=spend_usages,
                    includes_subscription=subscription,
                )
            )
    return (
        sorted(
            observations,
            key=lambda item: (
                item.timestamp,
                item.context_id,
                item.run_id,
                item.step_seq,
            ),
        ),
        tuple(naming),
        (*requests, *naming),
        includes_subscription,
    )


__all__ = [
    "ContextHistoryPort",
    "ModelIdentityResolver",
    "build_usage_view",
]
