"""The one retry backoff every event source and inbound channel waits by.

The source supervision contract (``docs/architecture/event-system.md``)
retries a transient failure, and a source unavailable as a whole, with this
backoff. It lives here so the Host and a provider adapter wait by the same
bound.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SourceBackoff:
    """The delay before the next attempt, doubling from the first to a ceiling."""

    first_delay_seconds: float
    max_delay_seconds: float

    def delay(self, failures: int) -> float:
        """The wait after `failures` consecutive failures (the first is 1)."""

        if failures < 1:
            raise ValueError(f"SourceBackoff.delay requires failures >= 1; {failures=}")
        return min(
            self.first_delay_seconds * 2 ** min(failures - 1, 32),
            self.max_delay_seconds,
        )


SOURCE_RETRY_BACKOFF = SourceBackoff(first_delay_seconds=1.0, max_delay_seconds=300.0)


__all__ = ["SOURCE_RETRY_BACKOFF", "SourceBackoff"]
