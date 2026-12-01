"""The one statement of what a Step failure is, for comparing observations."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.kernel.execution.models import StepError


@dataclass(frozen=True)
class StepFailureSignature:
    category: str
    location: str
    # What failed there: the raised exception's type, and the code of a typed
    # operation failure, when the Agent's code raised; otherwise the summary
    # the Host states for that condition.
    kind: str


def failure_signature(error: StepError) -> StepFailureSignature:
    """Category, location and kind, normalised for comparison.

    An exception the Agent's code raised is its type (and the typed operation
    failure's code), never its message: the message can carry a value that
    differs on every attempt. A failure the Host states without such a raise
    is its summary, which the producer keeps free of dynamic text.
    `agent_sentence` is never part of it: what a producer states only to the
    Agent never makes two failures differ.
    """

    if error.exception_type is not None:
        kind = error.exception_type
        if error.failure_code is not None:
            kind = f"{kind}:{error.failure_code}"
    else:
        kind = " ".join(error.developer.summary.split()).casefold()
    return StepFailureSignature(
        category=error.category.value,
        location=error.location.strip().casefold(),
        kind=kind,
    )
