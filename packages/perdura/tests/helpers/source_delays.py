"""The waits a failing source asks for, recorded instead of waited out."""

from dataclasses import dataclass, field
from types import SimpleNamespace

import anyio
import pytest
from perdura.app.source_retries import SourceRetries


@dataclass
class SourceDelays:
    """Which consecutive failure each wait was asked for, in order."""

    seconds: float
    asked: list[int] = field(default_factory=list)

    def delay(self, count: int) -> float:
        del count
        return self.seconds


class DrivenClock:
    """The time by which a source is up or away, moved by the test alone."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, retry_after: float | None = None
    ) -> None:
        self.now = 1000.0
        monkeypatch.setattr(
            "perdura.app.source_retries.anyio",
            SimpleNamespace(
                current_time=lambda: self.now,
                sleep=anyio.sleep,
                CancelScope=anyio.CancelScope,
            ),
        )
        if retry_after is not None:
            monkeypatch.setattr(
                "perdura.app.source_retries.SOURCE_RETRY_BACKOFF",
                SourceDelays(retry_after),
            )


def tell_every_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let each outage count as one that lasts, from its first failure on."""

    monkeypatch.setattr(SourceRetries, "lasting", True)


def record_source_delays(
    monkeypatch: pytest.MonkeyPatch, *, seconds: float = 0.0
) -> SourceDelays:
    """Let every source try again after `seconds`, and tell each of its outages."""

    delays = SourceDelays(seconds)
    failed = SourceRetries.failed

    def recorded(retries: SourceRetries) -> float:
        wait = failed(retries)
        delays.asked.append(retries.failures)
        return wait

    monkeypatch.setattr(SourceRetries, "failed", recorded)
    monkeypatch.setattr("perdura.app.source_retries.SOURCE_RETRY_BACKOFF", delays)
    tell_every_outage(monkeypatch)
    return delays


__all__ = ["DrivenClock", "SourceDelays", "record_source_delays", "tell_every_outage"]
