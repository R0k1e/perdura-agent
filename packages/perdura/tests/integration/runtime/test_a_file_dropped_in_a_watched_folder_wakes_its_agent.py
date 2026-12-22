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
from pathlib import Path

import pytest
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.losing_watcher import LosingNativeNotifications
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.plugin.events import FileEventSource
from perdura.kernel.context.state import ContextState
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]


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


def _rewrite_in_place(folder: Path) -> None:
    """Rewrite the existing file through its own inode, leaving the folder's entries."""

    with (folder / "report.csv").open("r+", encoding="utf-8") as report:
        report.seek(0, 2)
        report.write("south,20\n")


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
                and parked(current),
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
                # The firing started a second inference, which has ended.
                and len(current.code_runs.admissions) == 2
                and parked(current),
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
