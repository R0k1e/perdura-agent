"""An Agent waiting for a file the person named wakes once when it arrives.

The person says a file will arrive in one of their folders. The Agent watches
that folder and parks; the file then arrives from outside the Host, the way a
browser or an exporter delivers it, while nothing else happens in the Context.
Every case runs the Host's own notifications as shipped: nothing is replaced,
timed or polled. The woken Step reads what fired and returns it, so a second
wake would ask the scripted model for a Step it does not have.
"""

from __future__ import annotations

import os
import select
import threading
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.losing_watcher import LosingNativeNotifications
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import (
    FILE_WATCH_DIRECTORY_MISSING,
    EventSubscriptionOrigin,
    FileEventSource,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
)
from perdura.api.http.deps import HostServerState
from perdura.infra.runtime.native_notification import NativeNotificationRoot
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextIdentity
from perdura.sdk._generated.models import (
    FilesystemNamespace,
    FilesystemObjectExtent,
    PermissionLevel,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]

# How long the parked Context's log must stand still before the file arrives.
_QUIET_SECONDS = 3.0
_EXPORT = "date,amount\n2026-11-08,12.50\n2026-11-09,30.00\n"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit fixed file-watch subscribe/wait/suspend and mailbox-read/cancel/return Steps; the watch pattern and change kinds are repr-quoted data, not executable commands.",
)
def _wait_for_the_file(pattern: str, changes: tuple[str, ...]) -> tuple[object, ...]:
    return grounded_programs(
        execute_python_turn(
            "Waiting for the export the person named.",
            "export = await events.subscribe(\n"
            f"    source=events.source.file.watch([{pattern!r}], changes={list(changes)!r}),\n"
            "    action=events.action.msg(text='the export arrived'),\n"
            ")\n"
            "await scenario_work.wait(export)\n"
            "await suspend()",
        ),
        execute_python_turn(
            "The export arrived; reading what fired.",
            "fired = [item.gist for item in me.mailbox[me.step] "
            "if item.meta['name'] == 'event.fired']\n"
            "await scenario_work.cancel()",
        ),
        execute_python_turn("Returning what fired.", "return fired"),
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit one fixed file-watch subscribe Step that returns the refusal's kind, code, expected flag, directory and sentence; the watch pattern is repr-quoted data, not an executable command.",
)
def _subscribe_to_a_missing_folder(pattern: str) -> tuple[object, ...]:
    return grounded_programs(
        execute_python_turn(
            "Waiting for the export the person named.",
            "try:\n"
            "    await events.subscribe(\n"
            f"        source=events.source.file.watch([{pattern!r}]),\n"
            "        action=events.action.msg(text='the export arrived'),\n"
            "    )\n"
            "    refused = None\n"
            "except Exception as error:\n"
            "    refused = {\n"
            "        'kind': type(error).__name__,\n"
            "        'code': error.error.code,\n"
            "        'expected': error.error.expected,\n"
            "        'directory': error.error.details['directory'],\n"
            "        'sentence': error.error.agent_sentence,\n"
            "    }\n"
            "await scenario_work.cancel()",
        ),
        execute_python_turn("Returning the refusal.", "return refused"),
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
    return any(run.phase is RunPhase.WAITING for run in snapshot.runs) and any(
        item.active_wait is not None for item in snapshot.work.items
    )


async def _until_quiet(state: HostServerState, context_id: str) -> None:
    """Wait until the parked Context's log stops advancing.

    A log advance runs the binding's comparison too, so a file written while
    the Context is still settling its park would be found by that advance. The
    file arrives in an idle Context, which only the folder's own watch reports.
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


def _folder_rule(folder: Path) -> ObjectPermissionRuleDraft:
    return ObjectPermissionRuleDraft(
        object=FilesystemPermissionObject(
            instance_id=str(LOCAL_INSTANCE_ID),
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(folder.resolve()),
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ,
        lifetime=PermissionRuleLifetime.TASK,
    )


def _downloads(tmp_path: Path) -> Path:
    folder = tmp_path / "home" / "Downloads"
    folder.mkdir(parents=True)
    return folder


async def _wake_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    folder: Path,
    pattern: str,
    changes: tuple[str, ...],
    arrive: Callable[[Path], None],
    on_park: Callable[[], None] = lambda: None,
) -> tuple[list[object], int]:
    """Park an Agent on a folder watch, deliver the file, return what woke it.

    Returns what the woken Step read as fired and the watch's final fire count.
    """

    root = tmp_path / "instance"
    async with (
        scripted_inference(root, monkeypatch, _wait_for_the_file(pattern, changes)),
        open_lane_host(root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                goal="The export arrives tonight; summarise it when it does",
                spec=ContextCreateSpec(
                    model_id="fake-model",
                    mcp_servers=(),
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey("a-file-wait"),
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
        on_park()
        await _until_quiet(state, context_id)
        idle = _watch(await state.services.runtime.snapshot(ContextId(context_id)))
        assert idle is not None and idle[1] == 0, "a file already there fired"

        arrive(folder)

        completed = await wait_for_context_completion(
            host.sdk, SDKContextIdentity(context_id)
        )
        assert isinstance(completed, Success), completed
        result = completed.unwrap()
        final = await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda snapshot: _watch(snapshot) is not None,
            what="the finished Context",
        )

    assert result.status is ContextGoalStatus.RETURNED, result.error
    assert isinstance(result.output, list), result.output
    watch = _watch(final)
    assert watch is not None
    return result.output, watch[1]


def _gist(fired: object) -> tuple[object, object, object]:
    assert isinstance(fired, dict), fired
    event = fired["event"]
    assert isinstance(event, dict), event
    return (fired["text"], event["path"], event["change"])


def _download_by_rename(folder: Path) -> None:
    """Write a partial name, then rename it to the final one, as browsers do."""

    partial = folder / "export.csv.crdownload"
    partial.write_text(_EXPORT, encoding="utf-8")
    os.rename(partial, folder / "export.csv")


async def test_a_downloaded_file_renamed_into_place_wakes_its_agent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _downloads(tmp_path)

    fired, fire_count = await _wake_on(
        tmp_path,
        monkeypatch,
        folder=folder,
        pattern=f"{folder}/export.csv",
        changes=("created", "modified", "deleted"),
        arrive=_download_by_rename,
    )

    assert [_gist(item) for item in fired] == [
        ("the export arrived", "export.csv", "created")
    ]
    assert fire_count == 1


async def test_a_folder_named_through_a_symbolic_link_wakes_its_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The person names the folder by a spelling that is a link, as /tmp is on
    # macOS; the OS reports the file under the folder's resolved spelling.
    folder = _downloads(tmp_path)
    link = tmp_path / "shortcut"
    link.symlink_to(folder, target_is_directory=True)

    fired, fire_count = await _wake_on(
        tmp_path,
        monkeypatch,
        folder=folder,
        pattern=f"{link}/*.csv",
        changes=("created",),
        arrive=lambda target: (target / "export.csv").write_text(
            _EXPORT, encoding="utf-8"
        ),
    )

    assert [_gist(item) for item in fired] == [
        ("the export arrived", "export.csv", "created")
    ]
    assert fire_count == 1


def _export_into_a_new_folder(folder: Path) -> None:
    (folder / "nightly").mkdir()
    (folder / "nightly" / "export.csv").write_text(_EXPORT, encoding="utf-8")


async def test_a_file_in_a_subfolder_created_after_the_wait_wakes_its_agent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _downloads(tmp_path)

    fired, fire_count = await _wake_on(
        tmp_path,
        monkeypatch,
        folder=folder,
        pattern=f"{folder}/*.csv",
        changes=("created",),
        arrive=_export_into_a_new_folder,
    )

    assert [_gist(item) for item in fired] == [
        ("the export arrived", "nightly/export.csv", "created")
    ]
    assert fire_count == 1


# FSEvents drops single notifications under load without saying so. Linux's
# inotify does not, so only a platform with kernel directory notifications has
# the recovery these cases prove.
_lost_hints_are_recovered = pytest.mark.skipif(
    not hasattr(select, "kqueue"), reason="the platform's watcher loses no hint"
)


@_lost_hints_are_recovered
async def test_a_file_in_a_new_subfolder_wakes_its_agent_once_when_every_hint_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        LosingNativeNotifications,
    )
    folder = _downloads(tmp_path)

    fired, fire_count = await _wake_on(
        tmp_path,
        monkeypatch,
        folder=folder,
        pattern=f"{folder}/*.csv",
        changes=("created",),
        arrive=_export_into_a_new_folder,
    )

    assert [_gist(item) for item in fired] == [
        ("the export arrived", "nightly/export.csv", "created")
    ]
    assert fire_count == 1


@_lost_hints_are_recovered
async def test_a_file_in_an_existing_subfolder_wakes_its_agent_once_when_every_hint_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        LosingNativeNotifications,
    )
    folder = _downloads(tmp_path)
    (folder / "nightly").mkdir()

    fired, fire_count = await _wake_on(
        tmp_path,
        monkeypatch,
        folder=folder,
        pattern=f"{folder}/*.csv",
        changes=("created",),
        arrive=lambda target: (target / "nightly" / "export.csv").write_text(
            _EXPORT, encoding="utf-8"
        ),
    )

    assert [_gist(item) for item in fired] == [
        ("the export arrived", "nightly/export.csv", "created")
    ]
    assert fire_count == 1


@_lost_hints_are_recovered
async def test_a_file_written_before_the_watch_is_armed_wakes_its_agent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy Host can arm the folder's watch after the Agent has parked.

    The export lands in an existing subfolder after the subscription is
    registered but before the watcher's first census, so that census reads it
    as already there and no hint follows it. It was written after the Agent
    asked, so the Agent is owed it.
    """

    folder = _downloads(tmp_path)
    (folder / "nightly").mkdir()
    arrived = threading.Event()

    class ArmedAfterTheExport(LosingNativeNotifications):
        def __init__(self, roots: tuple[NativeNotificationRoot, ...]) -> None:
            super().__init__(roots)
            self.watches_the_folder = any(
                root.host_path == folder.resolve() for root in roots
            )

        async def start(self) -> None:
            if self.watches_the_folder:
                await anyio.to_thread.run_sync(arrived.wait, abandon_on_cancel=True)
            await super().start()

    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        ArmedAfterTheExport,
    )

    def export_then_arm(target: Path) -> None:
        (target / "nightly" / "export.csv").write_text(_EXPORT, encoding="utf-8")
        arrived.set()

    fired, fire_count = await _wake_on(
        tmp_path,
        monkeypatch,
        folder=folder,
        pattern=f"{folder}/*.csv",
        changes=("created",),
        arrive=export_then_arm,
    )

    assert [_gist(item) for item in fired] == [
        ("the export arrived", "nightly/export.csv", "created")
    ]
    assert fire_count == 1


@_lost_hints_are_recovered
async def test_a_file_written_while_the_watch_is_rearmed_wakes_its_agent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder's watch is rearmed when the parked Run's own roots drop.

    A busy Host can still be arming the replacement when the export lands in
    an existing subfolder, so the replacement's first census reads it as
    already there and no hint follows it. The previous watch never read it,
    so the Agent is owed it.
    """

    folder = _downloads(tmp_path)
    (folder / "nightly").mkdir()
    arrived = threading.Event()

    class RearmedAfterTheExport(LosingNativeNotifications):
        def __init__(self, roots: tuple[NativeNotificationRoot, ...]) -> None:
            super().__init__(roots)
            # Only the parked Context's watch is the folder alone: while the
            # Run is live its own roots are watched beside it.
            self.watches_only_the_folder = [root.host_path for root in roots] == [
                folder.resolve()
            ]

        async def start(self) -> None:
            if self.watches_only_the_folder:
                await anyio.to_thread.run_sync(arrived.wait, abandon_on_cancel=True)
            await super().start()

    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        RearmedAfterTheExport,
    )

    def export_then_rearm(target: Path) -> None:
        (target / "nightly" / "export.csv").write_text(_EXPORT, encoding="utf-8")
        arrived.set()

    fired, fire_count = await _wake_on(
        tmp_path,
        monkeypatch,
        folder=folder,
        pattern=f"{folder}/*.csv",
        changes=("created",),
        arrive=export_then_rearm,
    )

    assert [_gist(item) for item in fired] == [
        ("the export arrived", "nightly/export.csv", "created")
    ]
    assert fire_count == 1


@_lost_hints_are_recovered
async def test_a_file_written_before_the_folder_is_first_read_wakes_its_agent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy Host can arm the Run's own watch only after the Agent subscribed.

    That watch holds the Run's roots, not the folder, so its census reads
    nothing of the folder; the export then lands before the folder's watch is
    armed. The folder's first census is the one that judges the subscription,
    and the export was written after the Agent asked.
    """

    folder = _downloads(tmp_path)
    (folder / "nightly").mkdir()
    subscribed = threading.Event()
    arrived = threading.Event()

    class ArmedLate(LosingNativeNotifications):
        def __init__(self, roots: tuple[NativeNotificationRoot, ...]) -> None:
            super().__init__(roots)
            self.armed_after = (
                arrived
                if any(root.host_path == folder.resolve() for root in roots)
                else subscribed
            )

        async def start(self) -> None:
            await anyio.to_thread.run_sync(
                self.armed_after.wait, abandon_on_cancel=True
            )
            await super().start()

    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", ArmedLate
    )

    def export_then_arm(target: Path) -> None:
        (target / "nightly" / "export.csv").write_text(_EXPORT, encoding="utf-8")
        arrived.set()

    fired, fire_count = await _wake_on(
        tmp_path,
        monkeypatch,
        folder=folder,
        pattern=f"{folder}/*.csv",
        changes=("created",),
        arrive=export_then_arm,
        on_park=subscribed.set,
    )

    assert [_gist(item) for item in fired] == [
        ("the export arrived", "nightly/export.csv", "created")
    ]
    assert fire_count == 1


async def test_a_file_already_there_wakes_its_agent_only_when_it_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _downloads(tmp_path)
    (folder / "export.csv").write_text("date,amount\n", encoding="utf-8")

    fired, fire_count = await _wake_on(
        tmp_path,
        monkeypatch,
        folder=folder,
        pattern=f"{folder}/export.csv",
        changes=("created", "modified"),
        arrive=_download_by_rename,
    )

    assert [(text, path) for text, path, _ in map(_gist, fired)] == [
        ("the export arrived", "export.csv")
    ]
    assert fire_count == 1


async def test_a_wait_on_a_folder_that_does_not_exist_yet_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _downloads(tmp_path)
    missing = folder / "exports"
    root = tmp_path / "instance"

    async with (
        scripted_inference(
            root, monkeypatch, _subscribe_to_a_missing_folder(f"{missing}/*.csv")
        ),
        open_lane_host(root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                goal="The export arrives tonight; summarise it when it does",
                spec=ContextCreateSpec(
                    model_id="fake-model",
                    mcp_servers=(),
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey("a-missing-folder"),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        completed = await wait_for_context_completion(
            host.sdk, SDKContextIdentity(context_id)
        )
        assert isinstance(completed, Success), completed
        result = completed.unwrap()
        final = await host_server_state(host.app).services.runtime.snapshot(
            ContextId(context_id)
        )

    assert result.status is ContextGoalStatus.RETURNED, result.error
    refused = result.output
    assert isinstance(refused, dict), refused
    assert (
        refused["kind"],
        refused["code"],
        refused["expected"],
        refused["directory"],
    ) == ("OperationFailed", FILE_WATCH_DIRECTORY_MISSING, True, str(missing))
    assert str(missing) in refused["sentence"]
    assert _watch(final) is None
    assert not missing.exists()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit fixed two-file subscribe, conjunctive wait, suspension and result Steps; both file paths are repr-quoted data.",
)
def _wait_for_both_files(first: Path, last: Path) -> tuple[object, ...]:
    return grounded_programs(
        execute_python_turn(
            "Wait for both exports.",
            f"first = await events.subscribe(source=events.source.file.watch([{str(first)!r}], changes=['created']), action=events.action.msg('first'))\n"
            f"last = await events.subscribe(source=events.source.file.watch([{str(last)!r}], changes=['created']), action=events.action.msg('last'))\n"
            "await scenario_work.wait([first, last])\nawait suspend()",
        ),
        execute_python_turn(
            "Both exports arrived.",
            "fired = [item.gist for item in me.mailbox[me.step] if item.meta['name'] == 'event.fired']\n"
            "await scenario_work.cancel()",
        ),
        execute_python_turn("Return both observed arrivals.", "return fired"),
    )


async def test_a_collection_wait_survives_suspension_and_wakes_only_on_the_last_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _downloads(tmp_path)
    first, last = folder / "first.csv", folder / "last.csv"
    programs = _wait_for_both_files(first, last)
    root = tmp_path / "instance"
    async with (
        scripted_inference(root, monkeypatch, programs),
        open_lane_host(root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                goal="Read both exports after they arrive",
                spec=ContextCreateSpec(
                    model_id="fake-model",
                    mcp_servers=(),
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey("collection-files"),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        server = host_server_state(host.app)
        parked = await wait_for_context_state(
            server,
            context_id=context_id,
            predicate=lambda snapshot: _parked(snapshot)
            and sum(
                item.subscription.origin is EventSubscriptionOrigin.AGENT
                for item in snapshot.events.subscriptions
            )
            == 2,
            what="the collection wait to park",
        )
        await _until_quiet(server, context_id)
        first.write_text(_EXPORT)
        partial = await wait_for_context_state(
            server,
            context_id=context_id,
            predicate=lambda snapshot: sum(
                item.fire_count for item in snapshot.events.subscriptions
            )
            == 1,
            what="only the first export to arrive",
        )
        await _until_quiet(server, context_id)
        quiet = await server.services.runtime.snapshot(ContextId(context_id))
        assert len(quiet.steps) == len(parked.steps)
        assert (
            sum(
                item.fire_count
                for item in partial.events.subscriptions
                if item.subscription.origin is EventSubscriptionOrigin.AGENT
            )
            == 1
        )
        last.write_text(_EXPORT)
        completed = await wait_for_context_completion(
            host.sdk, SDKContextIdentity(context_id)
        )
        assert isinstance(completed, Success), completed
        result = completed.unwrap()
    assert result.status is ContextGoalStatus.RETURNED, result.error
    assert isinstance(result.output, list)
    assert {item["text"] for item in result.output} == {"first", "last"}
