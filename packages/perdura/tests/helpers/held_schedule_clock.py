"""Schedules and command time of a Host, moved only by the test."""

from __future__ import annotations

from time import time

import anyio
import pytest
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.primitive.identities import OccurredAt


class HeldScheduleClock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = OccurredAt(time())
        self._changed = anyio.Event()
        clock = self

        async def wait_until(_clock: SystemScheduleClock, due_at: OccurredAt) -> None:
            while clock.now < due_at:
                await clock._changed.wait()

        monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
        monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _: clock.now)

    def move_to(self, instant: OccurredAt) -> None:
        self.now = instant
        previous, self._changed = self._changed, anyio.Event()
        previous.set()


__all__ = ["HeldScheduleClock"]
