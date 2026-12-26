"""Instances v0.1.4 wrote, unpacked, and a Host on them."""

from __future__ import annotations

import json
import sqlite3
import tarfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path

import anyio
import pytest
from perdura.infra.persistence.message_log.released_upgrade import timed_waits
from perdura.primitive.identities import OccurredAt

from helpers.held_schedule_clock import HeldScheduleClock
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport

_RELEASED = Path(__file__).parents[1] / "fixtures/persisted"
# The chat accounts the person kept.
_ACCOUNTS = 2


class PackedInstance:
    """A store, its Contexts by name, and the time its Host and upgrade read."""

    def __init__(
        self, name: str, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with tarfile.open(_RELEASED / name / "instance.tar.xz") as packed:
            packed.extractall(folder, filter="data")
        self.root = folder / "instance"
        self.ids: dict[str, str] = json.loads(
            (_RELEASED / name / "identities.json").read_text()
        )
        self.clock = HeldScheduleClock(monkeypatch)
        # The Host starts right after v0.1.4 stopped, so it missed no firing.
        self.clock.now = self.last_fact()
        monkeypatch.setattr(timed_waits, "time", lambda: float(self.clock.now))

    def stores(self) -> tuple[Path, ...]:
        return (
            self.root / "_instance/db/domain.db",
            *sorted((self.root / "contexts").glob("*/domain.db")),
        )

    def asked(self, statement: str) -> dict[Path, object]:
        """What each store answers to a statement with one value."""

        found: dict[Path, object] = {}
        for store in self.stores():
            with closing(
                sqlite3.connect(f"file:{store}?mode=ro", uri=True)
            ) as connection:
                (found[store],) = connection.execute(statement).fetchone()
        return found

    def last_fact(self) -> OccurredAt:
        times = self.asked("SELECT max(occurred_at) FROM message_log").values()
        return OccurredAt(max(float(str(at)) for at in times))

    @asynccontextmanager
    async def opened(self) -> AsyncIterator[LaneHost]:
        async with open_lane_host(self.root) as host:
            yield host


class LivedInstance(PackedInstance):
    """The Instance a person lived with."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__("released_lived_instance_1", folder, monkeypatch)
        self._transport = ScriptedFeishuTransport(monkeypatch)

    @asynccontextmanager
    async def opened(self) -> AsyncIterator[LaneHost]:
        """A Host whose chat accounts are connected."""

        self._transport.connections.clear()
        async with super().opened() as host:
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while len(self._transport.connections) < _ACCOUNTS:
                        await anyio.sleep(0.05)
                yield host
            finally:
                for _ in range(_ACCOUNTS):
                    self._transport.close()


__all__ = ["LivedInstance", "PackedInstance"]
