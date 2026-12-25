"""The waits a failing source asks for, recorded instead of waited out."""

from dataclasses import dataclass, field

import pytest
from perdura.infra.runtime.source_retries import SourceRetries


@dataclass
class SourceDelays:
    """Which consecutive failure each wait was asked for, in order."""

    seconds: float
    asked: list[int] = field(default_factory=list)

    def delay(self, count: int) -> float:
        del count
        return self.seconds


def record_source_delays(
    monkeypatch: pytest.MonkeyPatch, *, seconds: float = 0.0
) -> SourceDelays:
    """Let every source try again, and be told again, after `seconds`."""

    delays = SourceDelays(seconds)
    failed = SourceRetries.failed

    def recorded(retries: SourceRetries) -> float:
        wait = failed(retries)
        delays.asked.append(retries.failures)
        return wait

    monkeypatch.setattr(SourceRetries, "failed", recorded)
    monkeypatch.setattr(
        "perdura.infra.runtime.source_retries.SOURCE_RETRY_BACKOFF", delays
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.source_retries.SOURCE_NOTICE_BACKOFF", delays
    )
    return delays


__all__ = ["SourceDelays", "record_source_delays"]
