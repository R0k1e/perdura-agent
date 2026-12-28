"""Dashboard inference usage derivation.

Tokens, cost, and prompt-cache effectiveness are answers to different
questions about the same recorded inferences, so one pass produces them all.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from functools import partial
from typing import Protocol, TypedDict

from perdura.abi.observability import (
    CacheShareView,
    FailedModelCallsView,
    MeasuredCostView,
    UnstablePrefixView,
    UsageHistoryBucketView,
    UsageModelRowView,
    UsageSummaryView,
    UsageView,
)
from perdura.abi.plugin.provider import CostBasis
from perdura.abi.temporal import render_iso_timestamp
from perdura.infra.telemetry.usage_file import OutsideCalls
from perdura.kernel.context.code_run_state import inference_public_id
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.request_rows import recorded_requests
from perdura.kernel.context.rows import INFERENCE, addressed_inference
from perdura.kernel.execution.usage import (
    JobSpend,
    ModelCall,
    ModelPrices,
    RecordedRequest,
    UsageTally,
)
from perdura.kernel.messaging.rows import RowPage
from perdura.primitive.identities import ContextId, InferenceAddress

type ModelIdentityResolver = Callable[[str], tuple[str, str]]


class ContextHistoryPort(Protocol):
    """Whoever can put a question to every Context of the Instance."""

    def context_ids(self) -> tuple[ContextId, ...]: ...

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT: ...


_HISTORY_BUCKET_SECONDS = 300
_HISTORY_BUCKETS = 12


async def build_usage_view(
    runtime: ContextHistoryPort,
    resolve_model_identity: ModelIdentityResolver,
    *,
    prices: ModelPrices | None = None,
    outside: Iterable[OutsideCalls] = (),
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
    ordinary = UsageTally()
    maintenance = UsageTally()
    unstable = []
    by_model: defaultdict[tuple[str, str], UsageTally] = defaultdict(UsageTally)
    latest = int(time.time() // _HISTORY_BUCKET_SECONDS)
    history = {
        index: UsageTally()
        for index in range(latest - _HISTORY_BUCKETS + 1, latest + 1)
    }

    def count(at: float, calls: tuple[ModelCall, ...]) -> None:
        total.add_calls(calls)
        for call in calls:
            identity = (
                ("", "")
                if call.model_id is None
                else resolve_model_identity(call.model_id)
            )
            by_model[identity].add_calls((call,))
        bucket = history.get(int(at // _HISTORY_BUCKET_SECONDS))
        if bucket is not None:
            bucket.add_calls(calls)

    for owner in (context_id,) if context_id is not None else runtime.context_ids():
        requests, fault = await runtime.read(
            owner, partial(_requests, inference_id=inference_id)
        )
        if fault is not None:
            unstable.append(fault)
        for request in requests:
            count(request.completed_at, request.calls)
            (maintenance if request.maintenance else ordinary).add_calls(request.calls)
    for made in outside:
        count(made.at, made.calls)
    spend = total.spend(prices)
    rows = [
        UsageModelRowView(
            provider=provider, model_name=model_name, **_stated(tally.spend(prices))
        )
        for (provider, model_name), tally in by_model.items()
    ]
    return UsageView(
        ordinary=_cache_share(ordinary),
        maintenance=_cache_share(maintenance),
        unstable_prefixes=tuple(unstable),
        summary=UsageSummaryView(
            **_stated(spend),
            total_uncached_input_tokens=spend.usage.uncached_input_tokens or 0,
        ),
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


def _requests(
    rows: ContextRows, *, inference_id: InferenceAddress | None
) -> tuple[tuple[RecordedRequest, ...], UnstablePrefixView | None]:
    if inference_id is None:
        page = rows.page(
            INFERENCE,
            RowPage(lookup=("prefix_changed", "1"), newest_first=True, limit=1),
        )
        fault = page[0][1] if page else None
    else:
        fault = addressed_inference(rows, inference_id)
    return recorded_requests(rows, inference_id), (
        UnstablePrefixView(
            context_id=str(fault.context_id),
            inference_id=str(inference_public_id(fault.origin)),
            model_id=fault.model_id,
        )
        if fault is not None and fault.prefix_changed
        else None
    )


def _cache_share(tally: UsageTally) -> CacheShareView:
    usage = tally.spend().usage
    inputs = usage.input_tokens or 0
    return CacheShareView(
        input_tokens=inputs,
        read_share=None
        if not inputs or usage.cached_input_tokens is None
        else usage.cached_input_tokens / inputs,
        write_share=None
        if not inputs or usage.cache_write_input_tokens is None
        else usage.cache_write_input_tokens / inputs,
    )


class _StatedSpend(TypedDict):
    model_call_count: int
    unmeasured_call_count: int
    failed_calls: FailedModelCallsView
    cache_hit_count: int
    total_input_tokens: int
    total_cached_input_tokens: int
    total_cache_write_input_tokens: int
    total_output_tokens: int
    cache_hit_rate: float
    total_cost: float
    cost_basis: CostBasis
    includes_subscription: bool
    measured_cost: MeasuredCostView


# A display aggregate: a count no provider reported reads as 0 here, while the
# recorded usage keeps the honest None.
def _stated(spend: JobSpend) -> _StatedSpend:
    usage = spend.usage
    return {
        "model_call_count": spend.model_calls,
        "unmeasured_call_count": spend.unmeasured_calls,
        "failed_calls": spend.failed,
        "cache_hit_count": spend.cache_hits,
        "total_input_tokens": usage.input_tokens or 0,
        "total_cached_input_tokens": usage.cached_input_tokens or 0,
        "total_cache_write_input_tokens": usage.cache_write_input_tokens or 0,
        "total_output_tokens": usage.output_tokens or 0,
        "cache_hit_rate": usage.cache_hit_rate or 0.0,
        "total_cost": spend.total_cost or 0.0,
        "cost_basis": spend.cost_basis,
        "includes_subscription": spend.includes_subscription,
        "measured_cost": spend.measured_cost,
    }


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


__all__ = [
    "ContextHistoryPort",
    "ModelIdentityResolver",
    "build_usage_view",
]
