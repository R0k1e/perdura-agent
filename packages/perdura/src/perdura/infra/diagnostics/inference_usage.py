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

from perdura.abi.observability import (
    UsageHistoryBucketView,
    UsageModelRowView,
    UsageSummaryView,
    UsageView,
)
from perdura.abi.plugin.provider import UsageMetrics
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.code_run_state import inference_turn_public_id
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import (
    ModelPriceLookup,
    iter_inference_usage,
    run_naming_spend_usages,
    run_naming_uses_subscription,
    summarize_spend,
    total_usage,
    turn_spend_usages,
)
from perdura.primitive.identities import ContextId, InferenceAddress, RunId

type ModelIdentityResolver = Callable[[str], tuple[str, str]]


class ContextHistoryPort(Protocol):
    """Exact MessageLog-derived state needed by usage diagnostics."""

    def context_ids(self) -> tuple[ContextId, ...]: ...

    async def snapshot(self, context_id: ContextId) -> ContextState: ...


@dataclass(frozen=True)
class InferenceObservation:
    context_id: ContextId
    inference_id: InferenceAddress
    timestamp: float
    provider: str
    model_name: str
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
    resolve_price: ModelPriceLookup = lambda _model_id: None,
    subscriptions: frozenset[str] = frozenset(),
    context_id: ContextId | None = None,
    inference_id: InferenceAddress | None = None,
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
        inference_id=inference_id,
    )
    return UsageView(
        summary=_build_usage_summary_view(
            entries, naming, requests, includes_subscription
        ),
        history=tuple(_build_usage_history_views(entries)),
        by_model=tuple(_build_usage_by_model_views(entries)),
    )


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
    # Naming an Inference is spend but none of its turns: it counts in the
    # token and cost totals, not in the call count or the cache-hit rate.
    call_totals = total_usage(tuple(item.usage for item in entries))
    totals = total_usage((call_totals, *naming))
    spend = summarize_spend(requests, includes_subscription=includes_subscription)
    return UsageSummaryView(
        model_call_count=len(entries),
        cache_hit_count=sum(1 for item in entries if item.cache_realized_hit),
        total_input_tokens=totals.input_tokens or 0,
        total_cached_input_tokens=totals.cached_input_tokens or 0,
        total_cache_write_input_tokens=totals.cache_write_input_tokens or 0,
        total_uncached_input_tokens=totals.uncached_input_tokens or 0,
        total_output_tokens=totals.output_tokens or 0,
        cache_hit_rate=_cache_hit_rate(call_totals),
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
            "model_call_count": 0,
            "cache_hit_count": 0,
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
        call_timestamp = datetime.datetime.fromtimestamp(
            observation.timestamp,
            tz=datetime.UTC,
        )
        if call_timestamp < cutoff:
            continue
        bucket_minute = (call_timestamp.minute // bucket_minutes) * bucket_minutes
        bucket_key = render_iso_timestamp(
            call_timestamp.replace(
                minute=bucket_minute,
                second=0,
                microsecond=0,
            ).timestamp(),
            timezone_name="UTC",
        )
        bucket = buckets.get(bucket_key)
        if bucket is None:
            continue
        bucket["model_call_count"] += 1
        bucket["cache_hit_count"] += 1 if observation.cache_realized_hit else 0
        bucket["input_tokens"] += observation.input_tokens
        bucket["cached_input_tokens"] += observation.cached_input_tokens
        bucket["cache_write_input_tokens"] += observation.cache_write_input_tokens
        bucket["uncached_input_tokens"] += observation.uncached_input_tokens
        bucket["output_tokens"] += observation.output_tokens
    return [
        UsageHistoryBucketView(
            bucket_start=bucket_start,
            model_call_count=data["model_call_count"],
            cache_hit_count=data["cache_hit_count"],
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
        key=lambda row: (row.total_input_tokens, row.model_call_count),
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
        model_call_count=len(observations),
        cache_hit_count=sum(1 for item in observations if item.cache_realized_hit),
        total_input_tokens=totals.input_tokens or 0,
        total_cached_input_tokens=totals.cached_input_tokens or 0,
        total_cache_write_input_tokens=totals.cache_write_input_tokens or 0,
        cache_hit_rate=_cache_hit_rate(totals),
        total_cost=spend.total_cost or 0.0,
        cost_basis=spend.cost_basis,
        includes_subscription=spend.includes_subscription,
    )


async def _load_inference_observations(
    runtime: ContextHistoryPort,
    resolve_model_identity: ModelIdentityResolver,
    resolve_price: ModelPriceLookup,
    subscriptions: frozenset[str],
    *,
    context_id: ContextId | None = None,
    inference_id: InferenceAddress | None = None,
) -> tuple[
    list[InferenceObservation], tuple[UsageMetrics, ...], tuple[UsageMetrics, ...], bool
]:
    """Every model call, and the calls that named Inferences, in one read."""
    observations: list[InferenceObservation] = []
    naming: list[UsageMetrics] = []
    requests: list[UsageMetrics] = []
    includes_subscription = False
    selected_context_ids = (
        (context_id,) if context_id is not None else runtime.context_ids()
    )
    for selected_context_id in selected_context_ids:
        state = await runtime.snapshot(selected_context_id)
        if inference_id is not None and context_id == selected_context_id:
            inference_id = state.code_runs.canonical_inference_address(inference_id)
        naming.extend(
            run_naming_spend_usages(
                state,
                resolve_price,
                run_id=None if inference_id is None else RunId(str(inference_id)),
            )
        )
        includes_subscription |= run_naming_uses_subscription(
            state,
            subscriptions,
            run_id=None if inference_id is None else RunId(str(inference_id)),
        )
        for record in iter_inference_usage(
            state,
            selected_context_id,
            run_id=None if inference_id is None else RunId(str(inference_id)),
        ):
            spend_usages = record.spend_usages(resolve_price)
            requests.extend(spend_usages)
            subscription = bool(spend_usages) and record.model_id in subscriptions
            includes_subscription |= subscription
            observations.append(
                _observation(
                    record.usage,
                    context_id=selected_context_id,
                    inference_id=InferenceAddress(str(record.run_id)),
                    completed_at=record.terminal_at,
                    identity=resolve_model_identity(str(record.model_id)),
                    spend_usages=spend_usages,
                    includes_subscription=subscription,
                )
            )
        turns = (
            state.code_runs.turns
            if inference_id is None
            else state.code_runs.turns_of(inference_id)
        )
        for turn in turns:
            spend_usages = turn_spend_usages(turn, resolve_price)
            requests.extend(spend_usages)
            subscription = turn.model_id in subscriptions
            includes_subscription |= subscription
            observations.append(
                _observation(
                    turn.usage or UsageMetrics(),
                    context_id=selected_context_id,
                    inference_id=inference_turn_public_id(turn),
                    completed_at=turn.completed_at,
                    identity=("", "")
                    if turn.model_id is None
                    else resolve_model_identity(turn.model_id),
                    spend_usages=spend_usages,
                    includes_subscription=subscription,
                )
            )
    return (
        sorted(
            observations,
            key=lambda item: (item.timestamp, item.context_id, item.inference_id),
        ),
        tuple(naming),
        (*requests, *naming),
        includes_subscription,
    )


def _observation(
    usage: UsageMetrics,
    *,
    context_id: ContextId,
    inference_id: InferenceAddress,
    completed_at: float,
    identity: tuple[str, str],
    spend_usages: tuple[UsageMetrics, ...],
    includes_subscription: bool,
) -> InferenceObservation:
    # A display aggregate: a count the provider did not report reads as 0
    # here, while the recorded usage keeps the honest None.
    provider, model_name = identity
    return InferenceObservation(
        context_id=context_id,
        inference_id=inference_id,
        timestamp=completed_at,
        provider=provider,
        model_name=model_name,
        input_tokens=usage.input_tokens or 0,
        cached_input_tokens=usage.cached_input_tokens or 0,
        cache_write_input_tokens=usage.cache_write_input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        spend_usages=spend_usages,
        includes_subscription=includes_subscription,
    )


__all__ = [
    "ContextHistoryPort",
    "ModelIdentityResolver",
    "build_usage_view",
]
