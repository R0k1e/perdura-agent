"""Dashboard inference usage derivation.

Tokens, cost, and prompt-cache effectiveness are answers to different
questions about the same recorded inferences, so one pass produces them all.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable
from typing import Protocol

from perdura.abi.observability import (
    UsageHistoryBucketView,
    UsageModelRowView,
    UsageSummaryView,
    UsageView,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import (
    JobSpend,
    ModelPrices,
    UsageTally,
    recorded_requests,
)
from perdura.primitive.identities import ContextId, InferenceAddress

type ModelIdentityResolver = Callable[[str], tuple[str, str]]


class ContextHistoryPort(Protocol):
    """Exact MessageLog-derived state needed by usage diagnostics."""

    def context_ids(self) -> tuple[ContextId, ...]: ...

    async def snapshot(self, context_id: ContextId) -> ContextState: ...


_HISTORY_BUCKET_SECONDS = 300
_HISTORY_BUCKETS = 12


async def build_usage_view(
    runtime: ContextHistoryPort,
    resolve_model_identity: ModelIdentityResolver,
    *,
    prices: ModelPrices | None = None,
    context_id: ContextId | None = None,
    inference_id: InferenceAddress | None = None,
) -> UsageView:
    """Derive every usage view from one pass over the recorded provider calls.

    The views answer different questions about the same calls, so loading them
    once is both cheaper and the only way they are guaranteed to describe the
    same instant.
    """
    prices = ModelPrices() if prices is None else prices
    total = UsageTally()
    by_model: defaultdict[tuple[str, str], UsageTally] = defaultdict(UsageTally)
    latest = int(time.time() // _HISTORY_BUCKET_SECONDS)
    history = {
        index: UsageTally()
        for index in range(latest - _HISTORY_BUCKETS + 1, latest + 1)
    }
    for owner in (context_id,) if context_id is not None else runtime.context_ids():
        state = await runtime.snapshot(owner)
        selected = (
            state.code_runs.canonical_inference_address(inference_id)
            if inference_id is not None
            else None
        )
        for request in recorded_requests(state, selected):
            total.add_calls(request.calls)
            for call in request.calls:
                identity = (
                    ("", "")
                    if call.model_id is None
                    else resolve_model_identity(call.model_id)
                )
                by_model[identity].add_calls((call,))
            bucket = history.get(int(request.completed_at // _HISTORY_BUCKET_SECONDS))
            if bucket is not None:
                bucket.add_calls(request.calls)
    rows = [
        _model_row(provider, model_name, tally.spend(prices))
        for (provider, model_name), tally in by_model.items()
    ]
    return UsageView(
        summary=_summary(total.spend(prices)),
        history=tuple(
            _history_bucket(index * _HISTORY_BUCKET_SECONDS, tally.spend())
            for index, tally in history.items()
        ),
        by_model=tuple(
            sorted(
                rows,
                key=lambda row: (row.total_input_tokens, row.model_call_count),
                reverse=True,
            )
        ),
    )


# A display aggregate: a count no provider reported reads as 0 here, while the
# recorded usage keeps the honest None.
def _summary(spend: JobSpend) -> UsageSummaryView:
    usage = spend.usage
    return UsageSummaryView(
        model_call_count=spend.model_calls,
        unmeasured_call_count=spend.unmeasured_calls,
        failed_calls=spend.failed,
        cache_hit_count=spend.cache_hits,
        total_input_tokens=usage.input_tokens or 0,
        total_cached_input_tokens=usage.cached_input_tokens or 0,
        total_cache_write_input_tokens=usage.cache_write_input_tokens or 0,
        total_uncached_input_tokens=usage.uncached_input_tokens or 0,
        total_output_tokens=usage.output_tokens or 0,
        cache_hit_rate=usage.cache_hit_rate or 0.0,
        total_cost=spend.total_cost or 0.0,
        cost_basis=spend.cost_basis,
        includes_subscription=spend.includes_subscription,
        measured_cost=spend.measured_cost,
    )


def _history_bucket(start: int, spend: JobSpend) -> UsageHistoryBucketView:
    usage = spend.usage
    return UsageHistoryBucketView(
        bucket_start=render_iso_timestamp(float(start), timezone_name="UTC"),
        model_call_count=spend.model_calls,
        failed_call_count=spend.failed.call_count,
        cache_hit_count=spend.cache_hits,
        input_tokens=usage.input_tokens or 0,
        cached_input_tokens=usage.cached_input_tokens or 0,
        cache_write_input_tokens=usage.cache_write_input_tokens or 0,
        uncached_input_tokens=usage.uncached_input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        cache_hit_rate=usage.cache_hit_rate or 0.0,
    )


def _model_row(provider: str, model_name: str, spend: JobSpend) -> UsageModelRowView:
    usage = spend.usage
    return UsageModelRowView(
        provider=provider,
        model_name=model_name,
        model_call_count=spend.model_calls,
        unmeasured_call_count=spend.unmeasured_calls,
        failed_calls=spend.failed,
        cache_hit_count=spend.cache_hits,
        total_input_tokens=usage.input_tokens or 0,
        total_cached_input_tokens=usage.cached_input_tokens or 0,
        total_cache_write_input_tokens=usage.cache_write_input_tokens or 0,
        cache_hit_rate=usage.cache_hit_rate or 0.0,
        total_cost=spend.total_cost or 0.0,
        cost_basis=spend.cost_basis,
        includes_subscription=spend.includes_subscription,
        measured_cost=spend.measured_cost,
    )


__all__ = [
    "ContextHistoryPort",
    "ModelIdentityResolver",
    "build_usage_view",
]
