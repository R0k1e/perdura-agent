"""A Context whose store was refused, but is not damaged, opens again by itself.

Real Hosts: the descriptor table is really full, SQLite really refuses to open
or to grow the store, and the damaged store is really damaged. Only the full
disk met while opening is injected, at the call that opens the store.
"""

import errno
import os
import resource
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import aiosqlite
import anyio
import pytest
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from httpx import Response
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime import context_residency
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RETRY_SECONDS = 0.2


@pytest.fixture(autouse=True)
def _short_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(context_residency, "TRY_AGAIN_SECONDS", _RETRY_SECONDS)


@contextmanager
def _full_descriptor_table() -> Iterator[None]:
    """Leave this process no descriptor, and give them back on exit."""

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    held = [os.open(os.devnull, os.O_RDONLY)]
    # Room above the highest one in use, so that the limit covers every other.
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(held[0] + 64, 512), hard))
    try:
        while True:
            try:
                held.append(os.dup(held[0]))
            except OSError as error:
                assert error.errno == errno.EMFILE
                break
        yield
    finally:
        for descriptor in held:
            os.close(descriptor)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


class _Opens:
    """Every opening of one Context's owner, each preceded by `fault`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
        self.count = 0
        self.fault: Callable[[], None] | None = None
        original = SQLiteMessageLog.open

        async def opened(store: Path, **options):
            if store == path:
                self.count += 1
                if self.fault is not None:
                    self.fault()
            return await original(store, **options)

        monkeypatch.setattr(SQLiteMessageLog, "open", opened)


def _full_disk() -> None:
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


async def _workspace(root: Path) -> str:
    async with open_lane_host(root) as host:
        created = await host.http.post(
            "/ui-api/v1/contexts",
            json={"name": "Notes"},
            headers=headers("notes", "notes"),
        )
        assert created.status_code == 200, created.text
        return str(created.json()["context_id"])


async def _revision(host: LaneHost, context_id: str) -> int:
    read = await host.http.get(f"/ui-api/v1/contexts/{context_id}")
    assert read.status_code == 200, read.text
    return int(read.json()["revision"])


async def _change(
    host: LaneHost, context_id: str, instructions: str, revision: int
) -> Response:
    """Change the workspace, which opens the owner of its store."""

    key = f"instruct-{len(instructions)}"
    return await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}",
        json={"instructions": instructions, "expected_revision": revision},
        headers=headers(key, key),
    )


async def _instruct(host: LaneHost, context_id: str, instructions: str) -> Response:
    return await _change(
        host, context_id, instructions, await _revision(host, context_id)
    )


async def _stated(host: LaneHost) -> dict[str, object] | None:
    """What the health report says of Contexts that cannot open."""

    report = await host.http.get("/ui-api/v1/health")
    assert report.status_code == 200, report.text
    stated = [
        item for item in report.json()["items"] if item["id"] == "runtime.contexts"
    ]
    assert len(stated) <= 1
    return stated[0] if stated else None


async def _until_opened(host: LaneHost) -> None:
    """Wait without naming a Context, so nothing but the Host opens it."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while await _stated(host) is not None:
            await anyio.sleep(0.02)


def _refusal(answer: Response) -> dict[str, object]:
    assert answer.status_code == 503, answer.text
    return answer.json()["detail"]["detail"]


def _cause(context_id: str, failure: str) -> dict[str, object]:
    return {
        "context_id": context_id,
        "cause": "owner_failed",
        "failure": failure,
        "plugins": [],
    }


async def _row(host: LaneHost, context_id: str) -> dict[str, object]:
    listed = await host.http.get("/ui-api/v1/workspaces")
    assert listed.status_code == 200, listed.text
    (row,) = (
        item for item in listed.json()["items"] if item["context_id"] == context_id
    )
    return row


async def test_a_workspace_opens_again_when_descriptors_are_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        inference.answer_when("instructions_revision", "Noted.")
        workspace = await _workspace(root)
        opens = _Opens(monkeypatch, context_store_path(root, ContextId(workspace)))
        opens.fault = _full_disk
        async with open_lane_host(root) as host:
            refused = await _instruct(host, workspace, "Keep minutes.")
            assert _refusal(refused) == _cause(workspace, "disk_full")
            with _full_descriptor_table():
                opens.fault = None
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while (await _row(host, workspace)).get(
                        "unavailable_failure"
                    ) != "open_files_exhausted":
                        await anyio.sleep(0.02)
                read = await host.http.get(f"/ui-api/v1/contexts/{workspace}")
                assert _refusal(read) == _cause(workspace, "open_files_exhausted")
            await _until_opened(host)
            assert (await _row(host, workspace))["availability"] == "available"
            changed = await _instruct(host, workspace, "Keep short minutes.")
            assert changed.status_code == 200, changed.text


async def test_a_workspace_opens_again_when_the_disk_has_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        inference.answer_when("instructions_revision", "Noted.")
        workspace = await _workspace(root)
        opens = _Opens(monkeypatch, context_store_path(root, ContextId(workspace)))
        opens.fault = _full_disk
        async with open_lane_host(root) as host:
            assert await _stated(host) is None
            before = (await host.http.get("/ui-api/v1/health")).json()["status"]
            refused = await _instruct(host, workspace, "Keep minutes.")
            assert _refusal(refused) == _cause(workspace, "disk_full")
            # Nothing names the workspace from here on, and it is tried again.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while opens.count < 4:
                    await anyio.sleep(0.02)
            stated = await _stated(host)
            assert stated is not None
            assert stated["status"] == "warning"
            assert "disk full" in stated["message"]
            # The phone app opens only on the report's own status.
            assert (await host.http.get("/ui-api/v1/health")).json()["status"] == before
            opens.fault = None
            await _until_opened(host)
            changed = await _instruct(host, workspace, "Keep short minutes.")
            assert changed.status_code == 200, changed.text


async def test_a_store_refused_without_a_reason_is_not_called_damaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite says only that it cannot open the file, which is a directory here."""

    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        inference.answer_when("instructions_revision", "Noted.")
        workspace = await _workspace(root)
        store = context_store_path(root, ContextId(workspace))
        aside = store.with_name("aside")
        async with open_lane_host(root) as host:
            revision = await _revision(host, workspace)
            store.rename(aside)
            store.mkdir()
            # Facts read before answer the page of the workspace by themselves,
            # until a page that asks the store is refused.
            for page in ("/progress", ""):
                read = await host.http.get(f"/ui-api/v1/contexts/{workspace}{page}")
                assert _refusal(read) == _cause(workspace, "store_not_opened")
            refused = await _change(host, workspace, "Keep minutes.", revision)
            assert _refusal(refused) == _cause(workspace, "store_not_opened")
            assert await _stated(host) is not None
            await anyio.sleep(_RETRY_SECONDS * 2)
            store.rmdir()
            aside.rename(store)
            await _until_opened(host)
            changed = await _instruct(host, workspace, "Keep short minutes.")
            assert changed.status_code == 200, changed.text


async def test_a_store_the_permissions_page_finds_refused_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That page leaves a slow read behind; it still states a refused store."""

    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()):
        workspace = await _workspace(root)
        store = context_store_path(root, ContextId(workspace))
        aside = store.with_name("aside")
        async with open_lane_host(root) as host:
            store.rename(aside)
            store.mkdir()
            listed = await host.http.get(
                "/ui-api/v1/settings/instance/task-permissions"
            )
            assert listed.status_code == 200, listed.text
            assert "store_not_opened" in listed.text
            assert await _stated(host) is not None
            store.rmdir()
            aside.rename(store)
            await _until_opened(host)
            assert (await _row(host, workspace))["availability"] == "available"


@pytest.mark.parametrize("damage", ["overwritten", "missing"])
async def test_a_damaged_store_is_not_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()):
        workspace = await _workspace(root)
        store = context_store_path(root, ContextId(workspace))
        intact = store.read_bytes()
        if damage == "overwritten":
            store.write_bytes(b"not a store" * 99)
        else:
            store.unlink()
        opens = _Opens(monkeypatch, store)
        async with open_lane_host(root) as host:
            read = await host.http.get(f"/ui-api/v1/contexts/{workspace}")
            assert _refusal(read) == _cause(workspace, "store_failed")
            store.write_bytes(intact)
            await anyio.sleep(_RETRY_SECONDS * 4)
            stated = await _stated(host)
            assert stated is not None
            assert "store failed" in stated["message"]
            refused = await _change(host, workspace, "Keep minutes.", 1)
            assert _refusal(refused) == _cause(workspace, "store_failed")
            assert opens.count == 0


async def test_a_commit_refused_by_a_full_disk_leaves_the_workspace_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    connections: list[aiosqlite.Connection] = []
    connect = aiosqlite.connect

    def recorded(*arguments, **options) -> aiosqlite.Connection:
        connections.append(connect(*arguments, **options))
        return connections[-1]

    async with scripted_inference(root, monkeypatch, ()) as inference:
        # Each accepted change may be told in a request of its own.
        for _ in range(2):
            inference.answer_when("instructions_revision", "Noted.")
        workspace = await _workspace(root)
        store = context_store_path(root, ContextId(workspace))
        monkeypatch.setattr(aiosqlite, "connect", recorded)
        async with open_lane_host(root) as host:
            changed = await _instruct(host, workspace, "Keep minutes.")
            assert changed.status_code == 200, changed.text
            writer = await _writer(connections, store)
            # The database may not grow, which SQLite refuses as a full disk
            # once a write needs more than its free pages.
            await writer.execute("PRAGMA max_page_count = 1")
            before = await _revision(host, workspace)
            refused = await _instruct(host, workspace, "Keep minutes. " * 20_000)
            assert _refusal(refused) == _cause(workspace, "disk_full")
            assert await _revision(host, workspace) == before
            assert await _stated(host) is None

            await writer.execute("PRAGMA max_page_count = 1073741823")
            changed = await _instruct(host, workspace, "Keep short minutes.")
            assert changed.status_code == 200, changed.text


async def _writer(
    connections: list[aiosqlite.Connection], store: Path
) -> aiosqlite.Connection:
    """The owner's connection to `store`, among every one the Host opened."""

    for connection in reversed(connections):
        try:
            cursor = await connection.execute("PRAGMA database_list")
        except ValueError:
            # Closed since.
            continue
        (row,) = await cursor.fetchall()
        if Path(row[2]).resolve() == store.resolve():
            return connection
    raise AssertionError("the Host holds no connection to the workspace's store")
