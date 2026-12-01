"""A file subscription keeps working when its Host is killed and restarted.

The first Host registers three subscriptions, lets one of them fire, parks on
another and is killed by SIGKILL. The restarted Host receives no message for the
Context: only the binding itself can wake it. The wake then reports how often
each subscription fired, after further log advances have given the comparison
more chances to fire something twice.
"""

from __future__ import annotations

import asyncio
import select
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.losing_watcher import LosingNativeNotifications
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import FileEventSource
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.event_source_binding import FILE_SETTLE_SECONDS
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.wait import MessageWorkWait, awaited_subscription_id
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextIdentity
from pydantic import BaseModel, ConfigDict
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]

_WAITED = "inbox/*.txt"
_OLDER = "older/*.txt"
_FIRED = "fired/*.txt"

# Variants that lose every native notification, in both Hosts: the fire and the
# wake must come from the comparison and the kernel directory trigger alone.
_LOST_HINTS = frozenset({"lost_hints"})

# The existing file's time is set well before the registration, so it is older
# than the registration by more than any clock slack however fast this Step runs.
_SUBSCRIBE_AND_FIRE_ONE = execute_python_turn(
    "Watching three directories and firing one of them.",
    """import os
import time
from pathlib import Path

workdir = Path(me.workspace)
for name in ("inbox", "older", "fired"):
    (workdir / name).mkdir(parents=True, exist_ok=True)
existing = workdir / "older" / "existing.txt"
existing.write_text("written before any subscription\\n", encoding="utf-8")
long_ago = time.time() - 3600.0
os.utime(existing, (long_ago, long_ago))

waited = await events.subscribe(
    source=events.source.file.watch(["__WAITED__"], changes=["created"]),
    action=events.action.msg(text="the inbox changed"),
)
older = await events.subscribe(
    source=events.source.file.watch(["__OLDER__"], changes=["created", "modified"]),
    action=events.action.msg(text="an older file changed"),
)
fired = await events.subscribe(
    source=events.source.file.watch(["__FIRED__"], changes=["created"]),
    action=events.action.msg(text="the fired directory changed"),
)
(workdir / "fired" / "one.txt").write_text("fires before the kill\\n", encoding="utf-8")
await scenario_work.wait(fired)
await suspend()""".replace("__WAITED__", _WAITED)
    .replace("__OLDER__", _OLDER)
    .replace("__FIRED__", _FIRED),
)
_PARK_ON_THE_INBOX = execute_python_turn(
    "Parking on the inbox.",
    """await scenario_work.wait(waited)
await suspend()""",
)
_FIRST_HOST_PROGRAMS = grounded_programs(_SUBSCRIBE_AND_FIRE_ONE, _PARK_ON_THE_INBOX)

_ACKNOWLEDGE_THE_WAKE = execute_python_turn(
    "Woken by the inbox.",
    """woken = True""",
)
_READ_THE_FIRES = execute_python_turn(
    "Reading how often each subscription fired.",
    """report = {
    row["source"]["paths"][0]: row["fire_count"]
    for row in await events.list_subscriptions()
    if row["origin"] == "agent"
}
await scenario_work.cancel()""",
)
_RETURN_THE_REPORT = execute_python_turn(
    "Returning the report.",
    """return report""",
)
_RESTARTED_HOST_PROGRAMS = (
    _ACKNOWLEDGE_THE_WAKE,
    _READ_THE_FIRES,
    _RETURN_THE_REPORT,
)


class _ParkedContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId


def _file_subscription(snapshot: ContextState, pattern: str) -> EventSubscriptionRecord:
    return next(
        record
        for record in snapshot.events.subscriptions
        if isinstance(record.subscription.source, FileEventSource)
        and record.subscription.source.paths == (pattern,)
    )


def _fire_count(snapshot: ContextState, pattern: str) -> int:
    return _file_subscription(snapshot, pattern).fire_count


def _parked_on_inbox(snapshot: ContextState) -> bool:
    if not snapshot.runs or snapshot.runs[-1].phase is not RunPhase.WAITING:
        return False
    parked_run_id = snapshot.runs[-1].invocation.run_id
    subscription_id = _file_subscription(snapshot, _WAITED).subscription.subscription_id
    return any(
        (registration := item.active_wait) is not None
        and registration.run_id == parked_run_id
        and isinstance(registration.wait, MessageWorkWait)
        and tuple(map(awaited_subscription_id, registration.wait.matches))
        == (subscription_id,)
        for item in snapshot.work.items
    )


def _park_then_hold_for_the_kill(root: Path, connection: Connection, cut: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        if cut in _LOST_HINTS:
            monkeypatch.setattr(
                "perdura.infra.runtime.event_source_binding.NativeNotifications",
                LosingNativeNotifications,
            )
        async with (
            scripted_inference(root, monkeypatch, _FIRST_HOST_PROGRAMS) as inference,
            open_lane_host(root) as host,
        ):
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Watch an inbox across a Host restart",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("file-event-restart"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            # Earlier executions remain WAITING while the current Step
            # registers its inbox wait. Kill only after its suspend commits.
            parked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: inference.unserved_turns == 0
                and _parked_on_inbox(snapshot)
                and _fire_count(snapshot, _FIRED) == 1,
                what="the Context to park on its inbox after one fire",
            )
            assert _fire_count(parked, _WAITED) == 0
            assert _fire_count(parked, _OLDER) == 0
            hold_host_at_cut(
                connection,
                _ParkedContext(context_id=ContextId(context_id))
                .model_dump_json()
                .encode(),
            )

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


async def _write_until_it_fires(
    path: Path, *, state: HostServerState, context_id: ContextId
) -> None:
    """Write one file until the Context records its fire.

    An idle Context has no trigger but the notification, and the operating
    system can lose it. Rewriting the same file makes that loss harmless: the
    subscription asks only for `created`, so however many writes it takes, this
    one file can fire it once. Each rewrite waits longer than the settle
    window, since a file rewritten within it has not stopped changing.
    """

    deadline = anyio.current_time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
    revision = 0
    while anyio.current_time() < deadline:
        revision += 1
        path.write_text(f"written after the restart {revision}\n", encoding="utf-8")
        with anyio.move_on_after(FILE_SETTLE_SECONDS + 1.0):
            await wait_for_context_state(
                state,
                context_id=str(context_id),
                predicate=lambda snapshot: _fire_count(snapshot, _WAITED) > 0,
                what="the inbox subscription to fire after the restart",
            )
            return
    raise AssertionError(
        f"No file event fired within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s of "
        f"{revision} writes to {path.name} after the Host restarted"
    )


@pytest.mark.parametrize(
    "written",
    [
        "after_restart",
        "while_down",
        pytest.param(
            "lost_hints",
            marks=pytest.mark.skipif(
                not hasattr(select, "kqueue"),
                reason="the platform's watcher loses no hint",
            ),
        ),
    ],
)
async def test_a_waiting_file_subscription_wakes_its_context_after_a_host_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: str,
) -> None:
    root = tmp_path / "instance"
    if written in _LOST_HINTS:
        monkeypatch.setattr(
            "perdura.infra.runtime.event_source_binding.NativeNotifications",
            LosingNativeNotifications,
        )
    parked = _ParkedContext.model_validate_json(
        await kill_host_at_cut(_park_then_hold_for_the_kill, root, written)
    )
    context_id = parked.context_id
    inbox = context_workspace_root(root, context_id) / "inbox"
    assert inbox.is_dir()
    if written != "after_restart":
        (inbox / "while-down.txt").write_text("written while down\n", encoding="utf-8")

    async with (
        scripted_inference(root, monkeypatch, _RESTARTED_HOST_PROGRAMS) as inference,
        open_lane_host(root) as host,
    ):
        state = host_server_state(host.app)
        if written == "after_restart":
            await _write_until_it_fires(
                inbox / "after-restart.txt", state=state, context_id=context_id
            )
        else:
            await wait_for_context_state(
                state,
                context_id=str(context_id),
                predicate=lambda snapshot: _fire_count(snapshot, _WAITED) > 0,
                what="the file written while down to fire",
            )
        # A completion read answers at once while the Context is between
        # executions, so the wake's own Steps are waited for first.
        finished = await wait_for_context_state(
            state,
            context_id=str(context_id),
            predicate=lambda snapshot: inference.unserved_turns == 0
            and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
            what="the wake's Steps to finish",
        )
        inbox_fire = _file_subscription(finished, _WAITED).last_fired_message_id
        assert inbox_fire is not None
        assert finished.runs[-1].invocation.wake_message_id == inbox_fire
        completed = await wait_for_context_completion(
            host.sdk, SDKContextIdentity(str(context_id))
        )
        assert isinstance(completed, Success), completed
        run = completed.unwrap()
        assert run.status is ContextGoalStatus.RETURNED, run.error
        assert run.output == {_WAITED: 1, _OLDER: 0, _FIRED: 1}
        assert inference.unserved_turns == 0
