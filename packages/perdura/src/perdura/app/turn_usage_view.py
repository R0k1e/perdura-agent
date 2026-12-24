"""What one model request spent, as the execution views show it."""

from __future__ import annotations

from perdura.contracts.dashboard.code_runs import DashboardTurnUsageView
from perdura.kernel.execution.usage import ModelCall, spend_of


def usage_view(calls: tuple[ModelCall, ...]) -> DashboardTurnUsageView:
    """What one model request spent across its provider calls."""

    spend = spend_of(calls)
    return DashboardTurnUsageView(
        model_id=calls[0].model_id if calls else None,
        input_tokens=spend.usage.input_tokens or 0,
        cached_input_tokens=spend.usage.cached_input_tokens or 0,
        cache_write_input_tokens=spend.usage.cache_write_input_tokens or 0,
        output_tokens=spend.usage.output_tokens or 0,
        model_call_count=spend.model_calls,
        failed_calls=spend.failed,
    )


__all__ = ["usage_view"]
