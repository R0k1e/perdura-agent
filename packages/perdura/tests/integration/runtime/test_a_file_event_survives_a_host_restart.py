"""A file subscription keeps working when its Host is killed and restarted.

The first Host registers three subscriptions, lets one of them fire, goes idle
and is killed by SIGKILL. The restarted Host receives no message for the
Context: only the binding itself can wake it. The wake then reports how often
each subscription fired, after further log advances have given the comparison
more chances to fire something twice.

A restarted Host answers before it watches the files of every Agent. What is
written in between reaches the subscription that had already fired too.
"""

from __future__ import annotations

import asyncio
import select
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from anyio.abc import TaskGroup
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.host_context_observation import parked as inference_parked
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.losing_watcher import LosingNativeNotifications
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import EventSubscriptionStatus, FileEventSource
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.event_source_binding import (
    FILE_SETTLE_SECONDS,
    EventSourceBindingRuntime,
)
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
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
# than the registration by more than any clock slack however fast this code runs.
_SUBSCRIBE_AND_FIRE_ONE = code_tool_turn(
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
)
older = await events.subscribe(
    source=events.source.file.watch(["__OLDER__"], changes=["created", "modified"]),
)
fired = await events.subscribe(
    source=events.source.file.watch(["__FIRED__"], changes=["created"]),
)
(workdir / "fired" / "one.txt").write_text("fires before the kill\\n", encoding="utf-8")""".replace(
        "__WAITED__", _WAITED
    )
    .replace("__OLDER__", _OLDER)
    .replace("__FIRED__", _FIRED),
)
_FIRST_HOST_PROGRAMS = (
    _SUBSCRIBE_AND_FIRE_ONE,
    "The watches are registered.",
    "The first file arrived. I will keep watching.",
)

_READ_THE_FIRES = code_tool_turn(
    "Reading how often each subscription fired.",
    """report = {
    row["source"]["paths"][0]: row["fire_count"]
    for row in await events.list_subscriptions()
    if row["origin"] == "agent"
}
report""",
)
_RESTARTED_HOST_PROGRAMS = (
    _READ_THE_FIRES,
    "The counts are recorded.",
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


def _latest(snapshot: ContextState) -> InferenceAdmission:
    return max(snapshot.code_runs.admissions, key=lambda item: float(item.admitted_at))


def _parked_on_inbox(snapshot: ContextState) -> bool:
    if not inference_parked(snapshot) or inference_read_facts(snapshot)[
        -1
    ].phase is not (RunPhase.SUCCEEDED):
        return False
    return (
        _file_subscription(snapshot, _WAITED).status is EventSubscriptionStatus.ACTIVE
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
                    instructions="Watch an inbox across a Host restart",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("file-event-restart"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            # Kill only after registration and the first event's inference
            # have settled, leaving the live subscription as the sole waker.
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
            first_fire = _file_subscription(parked, _FIRED).last_fired_message_id
            assert first_fire is not None
            assert _latest(parked).origin.input_message_id == first_fire
            if cut == "before_the_reading":
                # Another program writes it, and nothing here lets the Host read
                # the folder again before it dies.
                folder = context_workspace_root(root, ContextId(context_id)) / "fired"
                (folder / "just-before.txt").write_text("written\n", encoding="utf-8")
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
        # executions, so the wake's own inference is waited for first.
        finished = await wait_for_context_state(
            state,
            context_id=str(context_id),
            predicate=lambda snapshot: inference.unserved_turns == 0
            and inference_parked(snapshot),
            what="the wake's inference to finish",
        )
        inbox_fire = _file_subscription(finished, _WAITED).last_fired_message_id
        assert inbox_fire is not None
        assert _latest(finished).origin.input_message_id == inbox_fire
        completed = await wait_for_store_completion(
            host.store_root, SDKContextIdentity(str(context_id))
        )
        assert isinstance(completed, Success), completed
        run = completed.unwrap()
        assert run.status is RunOutcomeStatus.RETURNED, run.error
        assert run.output == {_WAITED: 1, _OLDER: 0, _FIRED: 1}
        assert inference.unserved_turns == 0


async def test_files_no_host_read_reach_their_agent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    context_id = _ParkedContext.model_validate_json(
        await kill_host_at_cut(_park_then_hold_for_the_kill, root, "before_the_reading")
    ).context_id
    fired = context_workspace_root(root, context_id) / "fired"
    (fired / "while-down.txt").write_text("written while down\n", encoding="utf-8")
    # Its times are older than the restarted Host, as those of a saved download.
    aside = tmp_path / "moved.txt"
    aside.write_text("moved in\n", encoding="utf-8")
    may_watch = anyio.Event()
    start = EventSourceBindingRuntime.start

    async def held_start(
        self: EventSourceBindingRuntime, context: ContextId, group: TaskGroup
    ) -> None:
        await may_watch.wait()
        await start(self, context, group)

    monkeypatch.setattr(EventSourceBindingRuntime, "start", held_start)
    async with (
        scripted_inference(
            root, monkeypatch, ("A file came.", *("Another file came.",) * 3)
        ) as inference,
        open_lane_host(root) as host,
    ):
        answered = await host.sdk.contexts.list()
        assert isinstance(answered, Success), answered
        (fired / "written.txt").write_text("written\n", encoding="utf-8")
        aside.rename(fired / "moved.txt")
        may_watch.set()

        def told() -> str:
            return str([payload["messages"] for payload in inference.received_payloads])

        settled = await wait_for_context_state(
            host_server_state(host.app),
            context_id=str(context_id),
            predicate=lambda snapshot: inference_parked(snapshot)
            and all(
                f"fired/{name}.txt" in told()
                for name in ("just-before", "while-down", "written", "moved")
            ),
            what="every file to reach the Agent",
        )
        # The first one was told before the kill.
        assert _fire_count(settled, _FIRED) == 5
