"""Count the SQLite work a store does, measured in virtual-machine steps.

A store's cost contract ("this operation does not grow with the table") is
checked by counting what SQLite executes, never by timing it. Every connection
opened while the meter is installed reports each block of virtual-machine
instructions to the meter, whichever thread opened it, so a store that owns
its connection privately -- or opens one per call, or reaches SQLite through
aiosqlite's worker thread -- is measured without exposing that connection.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

STEPS_PER_TICK = 10
"""VM instructions between two meter ticks; the unit `SQLiteWorkMeter.steps` counts in."""


class SQLiteWorkMeter:
    """Virtual-machine steps executed on every connection opened after install."""

    def __init__(self) -> None:
        self._ticks = 0

    @property
    def steps(self) -> int:
        return self._ticks * STEPS_PER_TICK

    def reset(self) -> None:
        self._ticks = 0

    def measure(self, operation: Callable[[], object]) -> int:
        """The VM steps `operation` executes."""

        self.reset()
        operation()
        return self.steps

    def _tick(self) -> int:
        self._ticks += 1
        return 0


def install_sqlite_work_meter(monkeypatch: pytest.MonkeyPatch) -> SQLiteWorkMeter:
    """Meter every `sqlite3.connect` made for the rest of the test."""

    meter = SQLiteWorkMeter()
    real_connect = sqlite3.connect

    def metered_connect(
        database: str | Path,
        *,
        timeout: float = 5.0,
        check_same_thread: bool = True,
        uri: bool = False,
    ) -> sqlite3.Connection:
        connection = real_connect(
            database, timeout=timeout, check_same_thread=check_same_thread, uri=uri
        )
        connection.set_progress_handler(meter._tick, STEPS_PER_TICK)
        return connection

    monkeypatch.setattr(sqlite3, "connect", metered_connect)
    return meter
