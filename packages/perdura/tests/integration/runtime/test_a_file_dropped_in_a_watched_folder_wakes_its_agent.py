"""A change to a folder the person named wakes the Agent watching it.

The Agent watches a directory outside its Context and parks on the watch. A
stored directory rule is not a creation field and does not grant that watch.
The folder then changes from outside while nothing else happens in the Context:
a file is dropped into it, or a file already there is rewritten in place. macOS
FSEvents can lose that one notification under load without saying so; where the
Host watches through the kernel as well, the file-system notifier here is
replaced by one that delivers nothing, so only the Host's own kernel
notifications can wake the Agent.
"""

from __future__ import annotations

import select
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.losing_watcher import LosingNativeNotifications
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import FileEventSource
from perdura.api.http.deps import HostServerState
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]

# How long the parked Context's log must stand still before the folder changes.
_QUIET_SECONDS = 3.0


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit fixed file-watch subscribe/wait/suspend and mailbox-read/cancel/return Steps; watch pattern and change kind are repr-quoted data, not executable commands.",
)
def _watch_and_park(pattern: str, change: str) -> tuple[object, ...]:
    return grounded_programs(
        execute_python_turn(
            "Watching the folder the person named.",
            "tables = await events.subscribe(\n"
            f"    source=events.source.file.watch([{pattern!r}], changes=[{change!r}]),\n"
            ")\n"
            "await suspend()",
        ),
        execute_python_turn(
            "A table changed; reading what fired.",
            "fired = [item.gist for item in me.mailbox[me.step] "
            "if item.meta['name'] == 'event.fired']\n"
            "await scenario_work.cancel()",
        ),
        execute_python_turn("Returning what fired.", "return fired"),
    )


def _watch(snapshot: ContextState) -> tuple[FileEventSource, int] | None:
    return next(
        (
            (record.subscription.source, record.fire_count)
            for record in snapshot.events.subscriptions
            if isinstance(record.subscription.source, FileEventSource)
            and record.subscription.source.directory is not None
        ),
        None,
    )


def _parked(snapshot: ContextState) -> bool:
    return any(run.phase is RunPhase.WAITING for run in snapshot.runs)


async def _until_quiet(state: HostServerState, context_id: str) -> None:
    """Wait until the parked Context's log stops advancing.

    A log advance runs the binding's comparison too, so a file written while the
    Context is still settling its park would be found by that advance. The person
    drops the file into an idle Context, which only the folder's own watch reports.
    """

    runtime = state.services.runtime
    deadline = anyio.current_time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
    position = runtime.resident_state(ContextId(context_id)).log_position
    unchanged_since = anyio.current_time()
    while anyio.current_time() < deadline:
        await anyio.sleep(0.5)
        current = runtime.resident_state(ContextId(context_id)).log_position
        if current != position:
            position, unchanged_since = current, anyio.current_time()
        elif anyio.current_time() - unchanged_since >= _QUIET_SECONDS:
            return
    raise AssertionError(f"Context {context_id} kept advancing after it parked")


async def _parked_watch_sees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pattern: Callable[[Path], str],
    change: str,
    folder_change: Callable[[Path], None],
) -> tuple[list[object], int]:
    """Park an Agent on a folder watch, change the folder, return what woke it.

    Returns what the woken Step read as fired and the watch's final fire count.
    """

    if hasattr(select, "kqueue"):
        monkeypatch.setattr(
            "perdura.infra.runtime.event_source_binding.NativeNotifications",
            LosingNativeNotifications,
        )
    folder = tmp_path / "home" / "Downloads"
    folder.mkdir(parents=True)
    (folder / "report.csv").write_text("region,amount\nnorth,10\n", encoding="utf-8")
    root = tmp_path / "instance"

    async with (
        scripted_inference(root, monkeypatch, _watch_and_park(pattern(folder), change)),
        open_lane_host(root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Analyse every table that changes in Downloads",
                spec=ContextCreateSpec(
                    model_id="fake-model",
                    mcp_servers=(),
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey("a-watched-folder"),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        state = host_server_state(host.app)
        parked = await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda snapshot: _parked(snapshot)
            and _watch(snapshot) is not None,
            what="the Agent to park on its folder watch",
        )
        watch = _watch(parked)
        assert watch is not None
        assert (watch[0].directory, watch[1]) == (str(folder.resolve()), 0)
        await _until_quiet(state, context_id)

        folder_change(folder)

        await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda snapshot: (found := _watch(snapshot)) is not None
            and found[1] >= 1,
            what="the folder watch to fire for the change",
        )
        completed = await wait_for_store_completion(
            host.store_root, SDKContextIdentity(context_id)
        )
        assert isinstance(completed, Success), completed
        result = completed.unwrap()
        final = await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda snapshot: _watch(snapshot) is not None,
            what="the finished Context",
        )

    assert result.status is RunOutcomeStatus.RETURNED, result.error
    assert isinstance(result.output, list), result.output
    watch = _watch(final)
    assert watch is not None
    return result.output, watch[1]


def _gist(fired: object) -> tuple[object, object]:
    assert isinstance(fired, dict), fired
    event = fired["event"]
    assert isinstance(event, dict), event
    return (event["path"], event["change"])


async def test_a_file_dropped_while_the_agent_is_parked_wakes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired, fire_count = await _parked_watch_sees(
        tmp_path,
        monkeypatch,
        pattern=str,
        change="created",
        folder_change=lambda folder: (folder / "sales.csv").write_text(
            "region,amount\nsouth,20\n", encoding="utf-8"
        ),
    )

    assert [_gist(item) for item in fired] == [("sales.csv", "created")]
    assert fire_count == 1


def _rewrite_in_place(folder: Path) -> None:
    """Rewrite the existing file through its own inode, leaving the folder's entries."""

    with (folder / "report.csv").open("r+", encoding="utf-8") as report:
        report.seek(0, 2)
        report.write("south,20\n")


async def test_a_file_rewritten_in_place_while_the_agent_is_parked_wakes_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired, fire_count = await _parked_watch_sees(
        tmp_path,
        monkeypatch,
        pattern=lambda folder: f"{folder}/report.csv",
        change="modified",
        folder_change=_rewrite_in_place,
    )

    assert [_gist(item) for item in fired] == [("report.csv", "modified")]
    assert fire_count == 1


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Build a file subscription from repr-quoted fixture path and change data; the fixed Python source launches no process.",
)
def _native_watch_turn(pattern: str, change: str):
    return execute_python_turn(
        "Watch the named folder.",
        "await events.subscribe(\n"
        f"    source=events.source.file.watch([{pattern!r}], changes=[{change!r}]),\n"
        ")",
    )


@pytest.mark.parametrize("change", ["created", "modified"])
async def test_a_native_file_watch_wakes_the_idle_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    if hasattr(select, "kqueue"):
        monkeypatch.setattr(
            "perdura.infra.runtime.event_source_binding.NativeNotifications",
            LosingNativeNotifications,
        )
    folder = tmp_path / "Downloads"
    folder.mkdir()
    existing = folder / "report.csv"
    existing.write_text("region,amount\nnorth,10\n", encoding="utf-8")
    pattern = str(folder if change == "created" else existing)
    subscribe = _native_watch_turn(pattern, change)
    root = tmp_path / "instance"
    async with scripted_inference(
        root, monkeypatch, (subscribe, "Watching.")
    ) as inference:
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Watch the named folder for a change",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("native-watched-folder"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            state = host_server_state(host.app)
            registered = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda current: _watch(current) is not None
                and bool(current.runs)
                and current.runs[-1].settled_at is not None,
                what="the native workspace to register its watch and become idle",
            )
            before = _watch(registered)
            assert before is not None and before[1] == 0
            inference.load(("The file changed.",))
            if change == "created":
                (folder / "sales.csv").write_text("new", encoding="utf-8")
            else:
                _rewrite_in_place(folder)
            fired = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda current: (watch := _watch(current)) is not None
                and watch[1] == 1
                and any(
                    record.last_fired_message_id is not None
                    and any(
                        run.invocation.wake_message_id == record.last_fired_message_id
                        for run in current.runs
                    )
                    for record in current.events.subscriptions
                ),
                what="the file Event to wake the native workspace",
            )
            await inference.await_script_consumed()
            event_prompt = str(inference.received_payloads[-1]["messages"])
            expected_path = "sales.csv" if change == "created" else "report.csv"
            assert expected_path in event_prompt
            assert change in event_prompt
            after = _watch(fired)
            assert after is not None and after[0] == before[0]
            assert after[1] == 1
