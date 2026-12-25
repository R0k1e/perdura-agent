"""An upgrade cut off at any point goes on at the next start as if it had not been.

Each store is one a v0.1.4 Host left. A Host killed while it upgrades them has
published some stores and not others; the next start upgrades the rest, and
the stores then hold what an upgrade in one run writes. A Host that may open
too few files stops before it publishes a store it could not read all of.
"""

from __future__ import annotations

import asyncio
import errno
import os
import resource
import shutil
import sqlite3
from contextlib import closing
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import perdura.infra.persistence.message_log.store_publication as publication
import pytest
from helpers.context_view import ContextView, view_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import QueuedInferenceServer, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.primitive.durable_io import PublicationMode
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_PERSISTED = Path(__file__).parents[2] / "fixtures/persisted"
_GRANTS = _PERSISTED / "released_grants_1/grants_and_blocks"
_INSTANCE_STORE = "_instance/db/domain.db"
_POINTS = ("before the commit", "committed", "compacted", "published")
_UPGRADED = b"upgraded"
_STOPPED = b"stopped"
_LOW_LIMIT = 256


def _released(root: Path, released: Path) -> Path:
    shutil.copytree(released / "instance", root)
    for store in (root / "contexts").glob("*/domain.db"):
        # The fixture's empty owned directories have no tracked files.
        for name in ("workspace", "shared", "resources"):
            (store.parent / name).mkdir(exist_ok=True)
    return root


def _stores(root: Path) -> tuple[Path, ...]:
    return (root / _INSTANCE_STORE, *sorted((root / "contexts").glob("*/domain.db")))


def _revision(store: Path) -> int:
    with closing(sqlite3.connect(store)) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _held(root: Path) -> dict[str, list[str]]:
    """All each store holds, as the statements that write it again."""

    held = {}
    for store in _stores(root):
        assert _revision(store) == PERSISTENCE_FORMAT_REVISION
        with closing(sqlite3.connect(store)) as connection:
            held[store.relative_to(root).as_posix()] = list(connection.iterdump())
    return held


def _unpublished(root: Path) -> list[Path]:
    return [
        path
        for store in _stores(root)
        for path in store.parent.iterdir()
        if ".provisioning" in path.name
    ]


async def _open_until(root: Path, connection: Connection) -> None:
    async with open_lane_host(root):
        hold_host_at_cut(connection, _UPGRADED)


def _host_until_cut(root: Path, connection: Connection, cut: str) -> None:
    """Hold the Host at the cut of that number, counted over all its stores."""

    seen = 0

    def reached(store: Path, point: str) -> None:
        nonlocal seen
        if seen == int(cut):
            name = store.parent.relative_to(root).as_posix()
            hold_host_at_cut(connection, f"{name}: {point}".encode())
        seen += 1

    connect = sqlite3.connect
    publish = publication.publish_staged

    class UpgradeCopy(sqlite3.Connection):
        """The unpublished copy one store is upgraded on."""

        store: Path

        def commit(self) -> None:
            writes = self.in_transaction
            if writes:
                reached(self.store, "before the commit")
            super().commit()
            if writes:
                reached(self.store, "committed")

        def execute(self, sql: str, *parameters: object) -> sqlite3.Cursor:
            cursor = super().execute(sql, *parameters)
            if sql == "VACUUM":
                reached(self.store, "compacted")
            return cursor

    def open_store(database: object, **options: object) -> sqlite3.Connection:
        path = Path(str(database))
        if path.suffix != ".provisioning":
            return connect(database, **options)
        copy = connect(database, factory=UpgradeCopy, **options)
        copy.store = path
        return copy

    def publish_store(source: Path, target: Path, *, mode: PublicationMode) -> None:
        publish(source, target, mode=mode)
        reached(target, "published")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", open_store)
        patch.setattr(publication, "publish_staged", publish_store)
        asyncio.run(_open_until(root, connection))


async def _requests_until_rest(
    root: Path, inference: QueuedInferenceServer, expected: int
) -> int:
    """How often the opened Agents have asked the model once all of them rest."""

    def rests(view: ContextView) -> bool:
        return (
            inference.request_count >= expected
            and view.active_inference is None
            and not view.open_code_runs
            and not view.running_code
        )

    async with open_lane_host(root) as host:
        server = host_server_state(host.app)
        contexts = []
        for store in _stores(root)[1:]:
            with closing(sqlite3.connect(store)) as connection:
                ((name,),) = connection.execute(
                    "SELECT key FROM object WHERE kind = 'context'"
                ).fetchall()
            contexts.append(ContextId(name))
        for context_id in contexts:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await view_context(server.services.runtime, context_id)
        for context_id in contexts:
            await wait_for_context_state(
                server, context_id=context_id, predicate=rests, what="the Agent to rest"
            )
    return inference.request_count


@pytest.mark.parametrize(
    ("scenario", "requests"),
    [
        # What an upgrade in one run asks, measured on each store.
        ("released_command_ends_1/ended_before_its_run", 1),
        ("released_command_ends_1/ended_while_paused", 0),
        ("released_command_ends_1/ended_for_a_failed_run", 1),
        ("released_open_calls_1/opened_workspace", 4),
        ("released_open_calls_1/opened_helper", 4),
    ],
)
async def test_a_host_killed_at_any_commit_of_the_upgrade_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, requests: int
) -> None:
    once = _released(tmp_path / "once", _PERSISTED / scenario)
    await run_message_log_generation_upgrades(once, _stores(once))
    expected = _held(once)

    cuts: list[str] = []
    while True:
        root = _released(tmp_path / f"cut-{len(cuts)}", _PERSISTED / scenario)
        cut = await kill_host_at_cut(_host_until_cut, root, str(len(cuts)))
        if cut == _UPGRADED:
            break
        cuts.append(cut.decode())
        # The rest of the upgrade alone, on a copy: no Agent has gone on yet,
        # and a copy keeps none of the links the upgrade made between files.
        again = tmp_path / f"again-{len(cuts)}"
        shutil.copytree(root, again)
        await run_message_log_generation_upgrades(again, _stores(again))
        assert _held(again) == expected, cut

        async with scripted_inference(root, monkeypatch, ["Seen."] * 8) as inference:
            # Entering the script has upgraded the rest and cleared the copy. Only
            # a publication changes what the Agents find; until then they are
            # those of the first cut. The second start tells nothing again.
            for _ in range(2 if cut.endswith(b"published") or len(cuts) == 1 else 0):
                asked = await _requests_until_rest(root, inference, requests)
                assert asked == requests, cut
        assert not _unpublished(root), cut
    assert sorted(cuts) == sorted(
        f"{store.parent.relative_to(once).as_posix()}: {point}"
        for store in _stores(once)
        for point in _POINTS
    )


def _use_every_open_file(held: list[int]) -> None:
    while True:
        try:
            held.append(os.open(os.devnull, os.O_RDONLY))
        except OSError as error:
            assert error.errno == errno.EMFILE
            return


def _host_short_of_open_files(root: Path, connection: Connection, cut: str) -> None:
    """Start a Host whose files run out as the Instance reads a Context's grants.

    The limit is this process's own, and hard, so that the Host cannot raise it.
    """

    resource.setrlimit(resource.RLIMIT_NOFILE, (_LOW_LIMIT, _LOW_LIMIT))
    connect = sqlite3.connect
    contexts = (root / "contexts").as_posix()
    held: list[int] = []
    upgrading = False

    def open_store(database: object, **options: object) -> sqlite3.Connection:
        nonlocal upgrading
        if str(database).endswith(".provisioning"):
            upgrading = True
        elif upgrading and contexts in str(database):
            # What other Contexts and their processes would hold.
            _use_every_open_file(held)
        return connect(database, **options)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", open_store)
        try:
            asyncio.run(_open_until(root, connection))
        except BaseException:
            for descriptor in held:
                os.close(descriptor)
            assert held
            hold_host_at_cut(connection, _STOPPED)


async def test_a_host_short_of_open_files_loses_no_grant(tmp_path: Path) -> None:
    root = _released(tmp_path / "instance", _GRANTS)
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    released = [_revision(store) for store in _stores(root)]
    assert await kill_host_at_cut(_host_short_of_open_files, root, "") == _STOPPED
    assert resource.getrlimit(resource.RLIMIT_NOFILE) == limits
    # The start stopped before it published a store without the grants.
    assert [_revision(store) for store in _stores(root)] == released

    async with open_lane_host(root) as host:
        settings = await host.http.get("/ui-api/v1/settings/instance")
    assert settings.status_code == 200, settings.text
    (allowed,) = (
        field["effective_value"]
        for field in settings.json()["fields"]
        if field["key"] == "execution.always_allow"
    )
    assert [entry["target"] for entry in allowed] == [
        "/srv/ledger",
        "api.example.test:443",
        "mail-tools",
        "deploy 'the site'",
    ]
