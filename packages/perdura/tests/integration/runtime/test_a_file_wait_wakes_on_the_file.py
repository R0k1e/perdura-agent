"""An Agent waiting for a file the person named wakes once when it arrives.

The person says a file will arrive in one of their folders. The Agent watches
that folder and parks; the file then arrives from outside the Host, the way a
browser or an exporter delivers it, while nothing else happens in the Context.
Every case runs the Host's own notifications as shipped: nothing is replaced,
timed or polled. The woken inference is given what fired and replies, so a
second wake would ask the scripted model for a turn it does not have.
"""

from __future__ import annotations

import os
import select
import threading
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.context_view import ContextView, view_context
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.losing_watcher import LosingNativeNotifications
from helpers.native_inference_inputs import native_input_facts
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.plugin.events import (
    FILE_WATCH_DIRECTORY_MISSING,
    FileEventSource,
    FileEventValue,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
)
from perdura.api.http.deps import HostServerState
from perdura.infra.runtime.native_notification import NativeNotificationRoot
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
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


_WATCHING = "Watching the folder the person named."
_ARRIVED = "The export arrived."


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit one fixed file-watch subscribe CodeRun and a parking reply; the watch pattern and change kinds are repr-quoted data, not executable commands.",
)
def _wait_for_the_file(pattern: str, changes: tuple[str, ...]) -> tuple[object, ...]:
    return (
        code_tool_turn(
            "Waiting for the export the person named.",
            "export = await events.subscribe(\n"
            f"    source=events.source.file.watch([{pattern!r}], changes={list(changes)!r}),\n"
            ")",
        ),
        _WATCHING,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit one fixed file-watch subscribe CodeRun that returns the refusal's kind, code, expected flag, directory and sentence; the watch pattern is repr-quoted data, not an executable command.",
)
def _subscribe_to_a_missing_folder(pattern: str) -> tuple[object, ...]:
    return grounded_programs(
        execute_python_turn(
            "Waiting for the export the person named.",
            "try:\n"
            "    await events.subscribe(\n"
            f"        source=events.source.file.watch([{pattern!r}]),\n"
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
        # The refusal's sentence is longer than a returned value's excerpt.
        execute_python_turn("Returning the refusal.", written_report_return("refused")),
    )


def _watch(snapshot: ContextView) -> tuple[FileEventSource, int] | None:
    return next(
        (
            (record.subscription.source, record.fire_count)
            for record in snapshot.subscriptions
            if isinstance(record.subscription.source, FileEventSource)
            and record.subscription.source.directory is not None
        ),
        None,
    )


def _ended_with(note: str) -> Callable[[ContextView], bool]:
    return lambda snapshot: any(item.text == note for item in snapshot.notes)


async def _until_quiet(state: HostServerState, context_id: str) -> None:
    """Wait until the parked Context's log stops advancing.

    A log advance runs the binding's comparison too, so a file written while
    the Context is still settling its park would be found by that advance. The
    file arrives in an idle Context, which only the folder's own watch reports.
    """

    runtime = state.services.runtime
    deadline = anyio.current_time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
    position = (await view_context(runtime, ContextId(context_id))).position
    unchanged_since = anyio.current_time()
    while anyio.current_time() < deadline:
        await anyio.sleep(0.5)
        current = (await view_context(runtime, ContextId(context_id))).position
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

    Returns what the woken inference was given as fired and the watch's final fire count.
    """

    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root, monkeypatch, _wait_for_the_file(pattern, changes)
        ) as inference,
        open_lane_host(root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="The export arrives tonight; summarise it when it does",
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
            predicate=lambda snapshot: _ended_with(_WATCHING)(snapshot)
            and _watch(snapshot) is not None,
            what="the Agent to park on its folder watch",
        )
        watch = _watch(parked)
        assert watch is not None
        assert (watch[0].directory, watch[1]) == (str(folder.resolve()), 0)
        on_park()
        await _until_quiet(state, context_id)
        idle = _watch(await view_context(state.services.runtime, ContextId(context_id)))
        assert idle is not None and idle[1] == 0, "a file already there fired"

        # The one reply the woken inference gives; a second wake would ask for
        # a turn the script does not enqueue.
        inference.load((_ARRIVED,))
        arrive(folder)

        await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=_ended_with(_ARRIVED),
            what="the file Event to wake the Agent",
        )
        await inference.await_script_consumed()
        await _until_quiet(state, context_id)
        final = await view_context(state.services.runtime, ContextId(context_id))

    fired = [
        EventFired.model_validate(fact["body"]).source
        for fact in native_input_facts(inference, kinds={"event.fired"})
    ]
    watch = _watch(final)
    assert watch is not None
    return [_relative(item, folder) for item in fired], watch[1]


def _relative(fired: object, folder: Path) -> tuple[str, str]:
    assert isinstance(fired, FileEventValue), fired
    path = Path(fired.path)
    if path.is_absolute():
        path = path.relative_to(folder.resolve())
    return (path.as_posix(), str(fired.change))


def _gist(fired: object) -> tuple[object, object]:
    assert isinstance(fired, tuple), fired
    return fired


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

    assert [_gist(item) for item in fired] == [("export.csv", "created")]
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

    assert [_gist(item) for item in fired] == [("export.csv", "created")]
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

    assert [_gist(item) for item in fired] == [("nightly/export.csv", "created")]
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

    assert [_gist(item) for item in fired] == [("nightly/export.csv", "created")]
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

    assert [_gist(item) for item in fired] == [("nightly/export.csv", "created")]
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

    assert [_gist(item) for item in fired] == [("nightly/export.csv", "created")]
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

    assert [_gist(item) for item in fired] == [("nightly/export.csv", "created")]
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

    assert [_gist(item) for item in fired] == [("nightly/export.csv", "created")]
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

    assert [path for path, _ in map(_gist, fired)] == ["export.csv"]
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
                instructions="The export arrives tonight; summarise it when it does",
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
        completed = await wait_for_store_completion(
            host.store_root, SDKContextIdentity(context_id)
        )
        assert isinstance(completed, Success), completed
        result = completed.unwrap()
        final = await view_context(
            host_server_state(host.app).services.runtime, ContextId(context_id)
        )
        refused = await read_written_json_object(
            host.store_root, ContextId(context_id), context="missing folder refusal"
        )

    assert result.status is RunOutcomeStatus.RETURNED, result.error
    assert (
        refused["kind"],
        refused["code"],
        refused["expected"],
        refused["directory"],
    ) == ("OperationFailed", FILE_WATCH_DIRECTORY_MISSING, True, str(missing))
    assert str(missing) in refused["sentence"]
    assert _watch(final) is None
    assert not missing.exists()
