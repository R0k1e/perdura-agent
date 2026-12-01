"""Process-local absolute deadline contract shared by runtime boundaries."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class LocalDeadline:
    monotonic_at: float

    def __post_init__(self) -> None:
        if math.isnan(self.monotonic_at) or self.monotonic_at == float("-inf"):
            raise ValueError(
                "LocalDeadline.monotonic_at: expected a finite monotonic timestamp "
                "or +inf (idle-only); "
                f"monotonic_at={self.monotonic_at!r}"
            )

    @classmethod
    def idle_only(cls) -> LocalDeadline:
        """A decision deadline that does not impose a total wall clock.

        Streaming completions are bounded by stream idle liveness, not by
        ``decision_phase_timeout_seconds``. ``+inf`` is representable here
        because this is a process-local monotonic timestamp, not an
        ``OccurredAt``.
        """

        return cls(math.inf)

    @property
    def is_idle_only(self) -> bool:
        return math.isinf(self.monotonic_at)

    def remaining_seconds(self, monotonic_now: float) -> float:
        if not math.isfinite(monotonic_now):
            raise ValueError(
                "LocalDeadline.remaining_seconds: expected finite monotonic_now; "
                f"monotonic_now={monotonic_now!r}"
            )
        if self.is_idle_only:
            return math.inf
        return max(0.0, self.monotonic_at - monotonic_now)

    def transport_timeout_seconds(self, monotonic_now: float) -> float | None:
        """Remaining time for an SDK or HTTP timeout, or ``None`` if idle-only.

        ``None`` is the transport's "no total timeout" form. A non-finite
        number must not be projected into httpx or provider SDKs.
        """

        remaining = self.remaining_seconds(monotonic_now)
        if not math.isfinite(remaining):
            return None
        return remaining


__all__ = ["LocalDeadline"]
