"""Which Contexts of a real Host have an owner, seen without opening one."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
import yaml
from perdura.app.resting_contexts import ContextRest, RestingContexts
from perdura.infra.config.paths import instance_config_path
from perdura.infra.inbox.scheduler import ContextScheduler
from perdura.infra.runtime.context_residency import ContextResidencyCoordinator
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INFERENCE, INPUT, latest
from perdura.primitive.identities import ContextId

from helpers.conversation_runs import post_directed_message
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


async def until(
    host: LaneHost,
    context_id: ContextId,
    holds: Callable[[ContextRows], bool],
    what: str,
) -> None:
    """Wait until a question on the rows is answered yes; asking opens nothing."""

    contexts = host_server_state(host.app).services.runtime.contexts
    advances = contexts.subscribe(context_id)
    try:
        with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not await contexts.read(context_id, holds):
                await advances.receive()
            return
    finally:
        with anyio.CancelScope(shield=True):
            await advances.aclose()
    raise AssertionError(f"{context_id} never reached {what}")


def returned(rows: ContextRows) -> bool:
    last = latest(rows, INFERENCE)
    return (
        last is not None
        and last.lifecycle is not None
        and last.lifecycle.settled_at is not None
        and not has_open_code(rows)
    )


async def answer(host: LaneHost, context_id: ContextId, text: str) -> None:
    """Post a Message of the person and wait until the Agent is done with it."""

    message = await post_directed_message(host, str(context_id), text)

    def answered(rows: ContextRows) -> bool:
        return returned(rows) and any(
            entry.claimed_by is not None
            for entry in rows.where(INPUT, "source", message)
        )

    await until(host, context_id, answered, f"an answer to {text!r}")


async def inferences(host: LaneHost, context_id: ContextId) -> int:
    contexts = host_server_state(host.app).services.runtime.contexts
    return await contexts.read(context_id, lambda rows: len(rows.all(INFERENCE)))


def rest_after(store_root: Path, seconds: float) -> None:
    """Let a Host on this store close what has had nothing to do for so long."""

    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {"runtime": {"residency": {"code_idle_reclaim_seconds": seconds}}}
        ),
        encoding="utf-8",
    )


class ObservedResidency:
    """What the residency of a running Host opens, keeps and closes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.opened: Counter[ContextId] = Counter()
        # Asked whether it can rest, and left open for what it does or holds.
        self.kept: Counter[ContextId] = Counter()
        self.closed: Counter[ContextId] = Counter()
        self._served: set[ContextId] = set()
        self._started = False
        self._passed = anyio.Event()
        reconcile = ContextResidencyCoordinator.reconcile
        start = ContextScheduler.start
        stop = ContextScheduler.stop
        release = ContextSupervisor.release
        rests = RestingContexts.__call__
        holds_sessions = RuntimeDriverRegistry.holds_sessions

        async def reconciles(
            coordinator: ContextResidencyCoordinator,
            due: frozenset[ContextId] | None = None,
        ) -> None:
            await reconcile(coordinator, due)
            self._started = True
            self._notify()

        async def starts(scheduler: ContextScheduler, context_id: ContextId) -> None:
            await start(scheduler, context_id)
            self.opened[context_id] += 1
            self._served.add(context_id)
            self._notify()

        async def stops(scheduler: ContextScheduler, context_id: ContextId) -> None:
            await stop(scheduler, context_id)
            self._served.discard(context_id)
            self._notify()

        async def releases(contexts: ContextSupervisor, context_id: ContextId) -> bool:
            released = await release(contexts, context_id)
            self.closed[context_id] += released
            self._notify()
            return released

        async def judges(rule: RestingContexts, context_id: ContextId) -> ContextRest:
            rest = await rests(rule, context_id)
            self.kept[context_id] += rest is ContextRest.BUSY
            self._notify()
            return rest

        def holds(drivers: RuntimeDriverRegistry, context_id: ContextId) -> bool:
            held = holds_sessions(drivers, context_id)
            self.kept[context_id] += held
            self._notify()
            return held

        monkeypatch.setattr(ContextResidencyCoordinator, "reconcile", reconciles)
        monkeypatch.setattr(ContextScheduler, "start", starts)
        monkeypatch.setattr(ContextScheduler, "stop", stops)
        monkeypatch.setattr(ContextSupervisor, "release", releases)
        monkeypatch.setattr(RestingContexts, "__call__", judges)
        monkeypatch.setattr(RuntimeDriverRegistry, "holds_sessions", holds)

    def _notify(self) -> None:
        passed, self._passed = self._passed, anyio.Event()
        passed.set()

    def next_host(self) -> None:
        """Forget the last Host, before another starts on its store."""

        self._started = False
        self._served.clear()
        for counts in (self.opened, self.kept, self.closed):
            counts.clear()

    def resident(self, host: LaneHost, context_id: ContextId) -> bool:
        """Whether its work is served or its owner is open.

        The first Command opens the owner, so a timer may be served without one.
        """

        contexts = host_server_state(host.app).services.runtime.contexts
        return (
            context_id in self._served or contexts.open_position(context_id) is not None
        )

    async def started(self) -> None:
        """Wait until the Host has looked at every Context once."""

        await self._until(lambda: self._started, "The Host looked at no Context")

    async def closes(self, context_id: ContextId, times: int) -> None:
        await self._until(
            lambda: self.closed[context_id] >= times, f"{context_id} did not close"
        )

    async def rests(self, host: LaneHost, context_id: ContextId) -> None:
        """Wait until it has no owner, however often it closed before."""

        await self._until(
            lambda: not self.resident(host, context_id), f"{context_id} did not rest"
        )

    async def keeps(self, context_id: ContextId) -> None:
        """Wait until it is judged once more and left open."""

        judged = self.kept[context_id]
        await self._until(
            lambda: self.kept[context_id] > judged, f"{context_id} was not kept"
        )

    async def _until(self, holds: Callable[[], bool], failure: str) -> None:
        with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not holds():
                await self._passed.wait()
            return
        raise AssertionError(
            f"{failure}; opened={self.opened} kept={self.kept} closed={self.closed}"
        )


__all__ = [
    "ObservedResidency",
    "answer",
    "inferences",
    "rest_after",
    "returned",
    "until",
]
