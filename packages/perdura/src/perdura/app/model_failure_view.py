"""Project a recorded model-request failure onto its Dashboard view."""

from __future__ import annotations

from collections.abc import Callable

from perdura.contracts.dashboard.model_failure import DashboardModelFailureView
from perdura.kernel.execution.models import ModelRequestFailure


def dashboard_model_failure(
    failure: ModelRequestFailure | None,
    *,
    redact: Callable[[str], str] = lambda text: text,
) -> DashboardModelFailureView | None:
    """The view of a recorded failure, with the upstream text as one sentence."""

    if failure is None:
        return None

    def masked(value: str | None) -> str | None:
        return None if value is None else redact(value)

    return DashboardModelFailureView(
        code=failure.code,
        attempts=failure.attempts,
        upstream=masked(
            None if failure.upstream is None else failure.upstream.as_sentence()
        ),
        category=failure.category,
        cause_type=masked(failure.cause_type),
        cause=masked(failure.cause),
        status=failure.status,
        response_shape=masked(failure.response_shape),
        elapsed_ms=failure.elapsed_ms,
        calls=failure.calls,
    )


__all__ = ["dashboard_model_failure"]
