"""A damaged store of a released Instance stops the upgrade of no other store.

The upgrade of one store reads others: the Instance takes the grants of every
Context, and a Context and the one that made it read each other's open work.
Each test damages a store v0.1.4 left before anything was upgraded.
"""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from loguru import logger
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.store_layout import (
    instance_private_root,
    store_message_log_path,
)
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.persistence.message_log.released_upgrade.permission_entries import (
    add_released_grants_to_always_allow,
)
from perdura.kernel.context.rows import DELEGATION
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_PERSISTED = Path(__file__).parents[2] / "fixtures/persisted"
_GRANTS = _PERSISTED / "released_grants_1"
_CHILD = _PERSISTED / "released_step_work_1/child_published"


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    yield lines
    logger.remove(sink)


def _released(tmp_path: Path, source: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "instance"
    shutil.copytree(source / "instance", root)
    for store in (root / "contexts").glob("*/domain.db"):
        # The fixture's empty owned directories have no tracked files.
        for name in ("workspace", "shared", "resources"):
            (store.parent / name).mkdir(exist_ok=True)
    return root, json.loads((source / "identities.json").read_text())


def _first_page(store: Path) -> None:
    content = store.read_bytes()
    store.write_bytes(b"\xff" * 4096 + content[4096:])


def _cut_rule(store: Path) -> None:
    with closing(sqlite3.connect(store)) as connection, connection:
        damaged = connection.execute(
            "UPDATE actor_state_record SET payload_json = '{\"id\": ' "
            "WHERE partition = 'context.permission_rule' AND ordinal = 0"
        )
        assert damaged.rowcount == 1


def _revision(store: Path) -> int:
    with closing(sqlite3.connect(store)) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


async def _status(host: LaneHost, context_id: str) -> int:
    answer = await host.http.get(f"/ui-api/v1/contexts/{context_id}")
    return answer.status_code


@pytest.mark.parametrize("damage", [_first_page, _cut_rule])
async def test_damaged_grants_stop_only_their_context(
    tmp_path: Path, warnings: list[str], damage: Callable[[Path], None]
) -> None:
    root, ids = _released(tmp_path, _GRANTS / "removed_grant")
    store = context_store_path(root, ContextId(ids["archived_id"]))
    damage(store)
    damaged = store.read_bytes()
    async with open_lane_host(root) as host:
        assert await _status(host, ids["personal_id"]) == 200
        assert await _status(host, ids["archived_id"]) == 503
    assert store.read_bytes() == damaged
    personal = context_store_path(root, ContextId(ids["personal_id"]))
    assert _revision(personal) == PERSISTENCE_FORMAT_REVISION
    # The grants it lost are asked for again; the log says whose and why.
    assert any(store.parent.name in line for line in warnings)


async def test_a_creator_opens_beside_its_damaged_child_and_keeps_the_work(
    tmp_path: Path, warnings: list[str]
) -> None:
    root, ids = _released(tmp_path, _CHILD)
    personal, child = ContextId(ids["personal_id"]), ContextId(ids["workspace_id"])
    store = context_store_path(root, child)
    released = store.read_bytes()
    _first_page(store)
    async with open_lane_host(root) as host:
        assert await _status(host, child) == 503
        assert await _status(host, personal) == 200
        view = await view_context(
            host_server_state(host.app).services.runtime.contexts, personal
        )
        (delegation,) = view.ask(lambda rows: rows.all(DELEGATION))
        assert delegation.receiver_context_id == child
    assert any(store.parent.name in line for line in warnings)

    # Restored, the child takes up the same work.
    store.write_bytes(released)
    async with open_lane_host(root) as host:
        view = await view_context(
            host_server_state(host.app).services.runtime.contexts, child
        )
        assert delegation.work_item_id in {
            item.work_item_id for item in view.work_items
        }


async def test_a_child_opens_beside_its_damaged_creator(tmp_path: Path) -> None:
    root, ids = _released(tmp_path, _CHILD)
    _first_page(context_store_path(root, ContextId(ids["personal_id"])))
    async with open_lane_host(root) as host:
        listed = await host.http.get("/ui-api/v1/workspaces")
        (row,) = (
            item
            for item in listed.json()["items"]
            if item["context_id"] == ids["workspace_id"]
        )
        assert row["availability"] == "available"
    child = context_store_path(root, ContextId(ids["workspace_id"]))
    assert _revision(child) == PERSISTENCE_FORMAT_REVISION


class _UnreadableStore:
    """A store the disk fails to give for its first `failures` connections.

    No test can put a bad sector under a file, so the connection reports what
    SQLite reports for one.
    """

    def __init__(self, store: Path, failures: float) -> None:
        self.opened = 0
        self._name = store.parent.name
        self._failures = failures
        self._connect = sqlite3.connect

    def connect(self, database: object, **options: object) -> sqlite3.Connection:
        if self._name not in str(database):
            return self._connect(database, **options)
        self.opened += 1
        if self.opened > self._failures:
            return self._connect(database, **options)
        error = sqlite3.OperationalError("disk I/O error")
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR_READ
        error.sqlite_errorname = "SQLITE_IOERR_READ"
        raise error


async def test_a_bad_sector_stops_only_its_context(
    tmp_path: Path, warnings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, ids = _released(tmp_path, _GRANTS / "removed_grant")
    store = context_store_path(root, ContextId(ids["archived_id"]))
    unreadable = _UnreadableStore(store, failures=math.inf)
    monkeypatch.setattr(sqlite3, "connect", unreadable.connect)
    async with open_lane_host(root) as host:
        assert await _status(host, ids["personal_id"]) == 200
        assert await _status(host, ids["archived_id"]) == 503
    assert any(store.parent.name in line for line in warnings)


def test_a_disk_read_error_that_passes_loses_no_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, ids = _released(tmp_path, _GRANTS / "grants_and_blocks")
    store = context_store_path(root, ContextId(ids["context_id"]))
    instance = store_message_log_path(instance_private_root(root))
    with closing(sqlite3.connect(instance)) as connection:
        monkeypatch.setattr(
            sqlite3, "connect", _UnreadableStore(store, failures=2).connect
        )
        assert _always_allowed(connection) == 1


def _always_allowed(connection: sqlite3.Connection) -> int:
    """How many records the grants changed: the settings that hold them."""

    before = connection.total_changes
    add_released_grants_to_always_allow(connection)
    return connection.total_changes - before


def test_a_store_that_is_busy_loses_no_grant(tmp_path: Path) -> None:
    """The upgrade stops and runs again; it does not go on without the grants."""

    root, ids = _released(tmp_path, _GRANTS / "grants_and_blocks")
    store = context_store_path(root, ContextId(ids["context_id"]))
    instance = store_message_log_path(instance_private_root(root))
    with closing(sqlite3.connect(instance)) as connection:
        with closing(sqlite3.connect(store)) as busy:
            busy.execute("BEGIN EXCLUSIVE")
            with pytest.raises(sqlite3.OperationalError):
                add_released_grants_to_always_allow(connection)
            assert connection.total_changes == 0
        assert _always_allowed(connection) == 1


def test_a_store_in_a_folder_nobody_may_write_loses_no_grant(tmp_path: Path) -> None:
    root, ids = _released(tmp_path, _GRANTS / "grants_and_blocks")
    store = context_store_path(root, ContextId(ids["context_id"]))
    with closing(sqlite3.connect(store)) as connection:
        # As a released Host leaves it; the fixtures keep no log.
        connection.execute("PRAGMA journal_mode=WAL")
    instance = store_message_log_path(instance_private_root(root))
    store.parent.chmod(0o500)
    try:
        with closing(sqlite3.connect(instance)) as connection:
            assert _always_allowed(connection) == 1
    finally:
        store.parent.chmod(0o700)


@pytest.mark.parametrize("left", ["domain.db-shm", "domain.db-wal"])
async def test_a_store_that_is_gone_but_for_its_side_file_stops_only_its_context(
    tmp_path: Path, warnings: list[str], left: str
) -> None:
    root, ids = _released(tmp_path, _GRANTS / "removed_grant")
    store = context_store_path(root, ContextId(ids["archived_id"]))
    store.unlink()
    side_file = store.with_name(left)
    side_file.write_bytes(b"what was left")
    for _start in range(2):
        async with open_lane_host(root) as host:
            assert await _status(host, ids["personal_id"]) == 200
            assert await _status(host, ids["archived_id"]) == 503
        assert not store.exists()
        assert side_file.read_bytes() == b"what was left"
    assert any(store.parent.name in line for line in warnings)
