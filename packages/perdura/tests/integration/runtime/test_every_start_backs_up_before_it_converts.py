"""A start that converts the stores of v0.1.4 leaves a way back to them.

Each Instance is a copy of one a v0.1.4 Host left. However a start ends, the
stores of the older format exist whole: in place, or in the backup. Going back
to that backup survives a kill after any of its steps, and sets aside what the
Instance held until then.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import sqlite3
import stat
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from hashlib import sha256
from multiprocessing.connection import Connection
from pathlib import Path
from time import time

import perdura.infra.persistence.instance.upgrade_backup as upgrade_backup
import perdura.infra.persistence.message_log.store_publication as publication
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreInspection,
    inspect_instance_store_generation_sync,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_upgrade_backup_root,
    instance_upgrade_snapshot_root,
)
from perdura.infra.persistence.instance.store_readiness import (
    hold_validated_instance_store,
)
from perdura.infra.persistence.instance.upgrade_backup import (
    UpgradeBackupFailed,
    UpgradeRestoreUnfinished,
    back_up_before_conversion,
    backup_announcement,
    described_limits,
    finish_upgrade_restore,
    read_upgrade_backup,
    read_upgrade_restore,
    remove_upgrade_data,
    restore_upgrade_backup,
    retained_upgrade_data,
    set_aside_root,
)
from perdura.infra.persistence.instance.upgrade_snapshot import (
    restore_upgrade_snapshot,
    take_upgrade_snapshot,
)
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    InstanceLockUnavailable,
    instance_lock_path,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_PERSISTED = Path(__file__).parents[2] / "fixtures/persisted"
_HELPER = _PERSISTED / "released_open_calls_1/opened_helper"
_INSTANCE_STORE = Path("_instance/db/domain.db")
_RELEASED_REVISION = 1


def _released(root: Path) -> Path:
    shutil.copytree(_HELPER / "instance", root)
    secrets = root / "secrets"
    secrets.mkdir()
    (secrets / "secrets.json").write_text('{"kept": "then"}')
    return root


def _stores(root: Path) -> tuple[Path, ...]:
    return (
        root / _INSTANCE_STORE,
        *sorted((root / "contexts").glob("*/domain.db")),
    )


def _revision(store: Path) -> int:
    with closing(sqlite3.connect(store)) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _held(root: Path, base: Path | None = None) -> dict[str, object]:
    """What every store below `root` holds, by its place in the Instance."""

    held: dict[str, object] = {}
    for store in _stores(root):
        with closing(sqlite3.connect(store)) as connection:
            held[store.relative_to(base or root).as_posix()] = (
                _revision(store),
                list(connection.iterdump()),
            )
    return held


def _files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and "superseded" not in path.parts
        and not path.name.startswith("domain.db")
    }


def _holder(version: str = "9.9.9") -> InstanceLockHolder:
    return InstanceLockHolder(
        pid=os.getpid(),
        started_at=time(),
        runtime_id="backup-test",
        product_version=version,
    )


@asynccontextmanager
async def _started(root: Path) -> AsyncIterator[InstanceStoreInspection]:
    async with hold_validated_instance_store(
        instance_root=root, holder=_holder()
    ) as inspection:
        yield inspection


async def _start(root: Path) -> None:
    async with _started(root):
        pass


def _backed_up(root: Path) -> Path:
    return instance_upgrade_backup_root(root) / "stores"


def _superseded(root: Path) -> set[str]:
    return {path.name for path in (root / "_instance/superseded").iterdir()}


async def test_a_direct_start_backs_up_and_the_backup_restores_all(
    tmp_path: Path,
) -> None:
    root = _released(tmp_path / "instance")
    stores, files = _held(root), _files(root)
    with InstanceLock(path=instance_lock_path(root), holder=_holder("0.1.0")):
        pass

    # A whole Host: its Contexts drop what only the older version reads.
    async with open_lane_host(root):
        pass

    assert {_revision(store) for store in _stores(root)} == {
        PERSISTENCE_FORMAT_REVISION
    }
    assert _held(_backed_up(root)) == stores
    backup = read_upgrade_backup(root)
    assert backup is not None
    assert backup.product_version == "0.1.0"
    assert (backup.damaged, backup.missing, backup.left_out) == ((), (), ())
    assert described_limits(root, backup) is None
    assert {
        stat.S_IMODE(path.stat().st_mode) for path in _stores(_backed_up(root))
    } == {0o600}
    assert stat.S_IMODE(instance_upgrade_backup_root(root).stat().st_mode) == 0o700

    restored = restore_upgrade_backup(root)
    finish_upgrade_restore(root)

    assert _held(root) == stores
    after = _files(root)
    assert {name: after.get(name) for name in files} == files
    aside = set_aside_root(root, restored)
    assert {_revision(store) for store in _stores(aside)} == {
        PERSISTENCE_FORMAT_REVISION
    }
    assert _superseded(root) == {aside.name}


async def test_a_start_that_converts_nothing_backs_nothing_up(tmp_path: Path) -> None:
    root = _released(tmp_path / "instance")
    await _start(root)
    first = read_upgrade_backup(root)
    assert first is not None

    await _start(root)
    assert read_upgrade_backup(root) == first

    remove_upgrade_data(root)
    await _start(root)
    assert read_upgrade_backup(root) is None
    assert not _superseded(root)


def _start_until(root: Path, connection: Connection, cut: str) -> None:
    copy_store = upgrade_backup.copy_store
    publish_backup = upgrade_backup.publish_staged
    publish_store = publication.publish_staged

    def copied(source: Path, target: Path) -> bool:
        whole = copy_store(source, target)
        if cut == "a store is copied":
            hold_host_at_cut(connection, b"")
        return whole

    def published(source: Path, target: Path, **options: object) -> None:
        if cut == "the copy is complete":
            hold_host_at_cut(connection, b"")
        publish_backup(source, target, **options)
        if cut == "the backup is published":
            hold_host_at_cut(connection, b"")

    def converted(source: Path, target: Path, **options: object) -> None:
        publish_store(source, target, **options)
        own = target == root / _INSTANCE_STORE
        if cut == ("the Instance is converted" if own else "a Context is converted"):
            hold_host_at_cut(connection, b"")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(upgrade_backup, "copy_store", copied)
        patch.setattr(upgrade_backup, "publish_staged", published)
        patch.setattr(publication, "publish_staged", converted)
        asyncio.run(_start(root))


@pytest.mark.parametrize(
    "cut",
    [
        "a store is copied",
        "the copy is complete",
        "the backup is published",
        "the Instance is converted",
        "a Context is converted",
    ],
)
@pytest.mark.parametrize("earlier_backup", [False, True])
async def test_a_start_killed_at_any_point_keeps_the_older_format(
    tmp_path: Path, cut: str, earlier_backup: bool
) -> None:
    root = _released(tmp_path / "instance")
    stores = _held(root)
    if earlier_backup:
        # Of an upgrade whose version was left again: it ends with the next one.
        earlier = _backed_up(root) / _INSTANCE_STORE
        earlier.parent.mkdir(parents=True)
        earlier.write_bytes(b"earlier")

    await kill_host_at_cut(_start_until, root, cut)
    begun = _revision(root / _INSTANCE_STORE) != _RELEASED_REVISION
    assert begun is (cut in {"the Instance is converted", "a Context is converted"})
    if not begun:
        assert _held(root) == stores
    else:
        assert _held(_backed_up(root)) == stores

    await _start(root)

    assert {_revision(store) for store in _stores(root)} == {
        PERSISTENCE_FORMAT_REVISION
    }
    assert _held(_backed_up(root)) == stores
    assert _superseded(root) == {"upgrade-backup"}


async def test_too_little_space_converts_nothing(tmp_path: Path) -> None:
    root = _released(tmp_path / "instance")
    before = {store: store.read_bytes() for store in _stores(root)}
    free: list[int] = []

    def nothing_free(place: Path) -> int:
        free.append(0)
        assert place == root
        return 0

    with pytest.raises(UpgradeBackupFailed):
        back_up_before_conversion(
            inspect_instance_store_generation_sync(root),
            product_version=None,
            free_bytes=nothing_free,
        )

    assert free
    assert {store: store.read_bytes() for store in _stores(root)} == before
    assert not (root / "_instance/superseded").exists()


async def test_a_backup_that_fails_half_way_converts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _released(tmp_path / "instance")
    before = {store: store.read_bytes() for store in _stores(root)}
    copy_store = upgrade_backup.copy_store
    copied: list[Path] = []

    def disk_fills(source: Path, target: Path) -> bool:
        if copied:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        copied.append(source)
        return copy_store(source, target)

    monkeypatch.setattr(upgrade_backup, "copy_store", disk_fills)
    with pytest.raises(UpgradeBackupFailed):
        await _start(root)

    assert {store: store.read_bytes() for store in _stores(root)} == before
    assert not _superseded(root)
    monkeypatch.undo()
    await _start(root)
    assert read_upgrade_backup(root) is not None


async def test_the_snapshot_of_an_update_becomes_the_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _released(tmp_path / "instance")
    stores = _held(root)
    await take_upgrade_snapshot(root, return_revision="0123456789abcdef")
    copied: list[Path] = []
    copy_store = upgrade_backup.copy_store

    def copy_again(source: Path, target: Path) -> bool:
        copied.append(source)
        return copy_store(source, target)

    monkeypatch.setattr(upgrade_backup, "copy_store", copy_again)
    await _start(root)

    assert not copied
    backup = read_upgrade_backup(root)
    assert backup is not None
    assert backup.return_revision == "0123456789abcdef"
    # A released version ends its update by removing its snapshot.
    shutil.rmtree(instance_upgrade_snapshot_root(root))
    assert _held(_backed_up(root)) == stores


async def test_a_store_written_after_the_snapshot_is_copied(tmp_path: Path) -> None:
    root = _released(tmp_path / "instance")
    await take_upgrade_snapshot(root, return_revision="0123456789abcdef")
    # The person went on with the older version before starting this one.
    with closing(sqlite3.connect(root / _INSTANCE_STORE)) as connection:
        connection.execute("CREATE TABLE worked_on (at TEXT)")
        connection.commit()
    os.utime(root / _INSTANCE_STORE, (time() + 60, time() + 60))

    inspection = inspect_instance_store_generation_sync(root)
    assert back_up_before_conversion(inspection, product_version=None) is not None

    with closing(sqlite3.connect(_backed_up(root) / _INSTANCE_STORE)) as connection:
        assert not connection.execute("SELECT at FROM worked_on").fetchall()


async def test_damage_does_not_prevent_the_backup(tmp_path: Path) -> None:
    root = _released(tmp_path / "instance")
    damaged, gone, *_rest = _stores(root)[1:]
    damaged.write_bytes(b"not a store" * 99)
    lying = damaged.with_name("domain.db-wal")
    lying.write_bytes(b"nor a journal")
    shutil.rmtree(gone.parent)
    with InstanceLock(path=instance_lock_path(root), holder=_holder()):
        inspection = inspect_instance_store_generation_sync(root)
        backup = back_up_before_conversion(inspection, product_version=None)

    assert backup is not None
    assert backup.damaged == (damaged.relative_to(root),)
    assert backup.missing is not None
    assert [
        sha256(context.context_id.encode()).hexdigest() for context in backup.missing
    ] == [gone.parent.name]
    await _start(root)
    restore_upgrade_backup(root)
    finish_upgrade_restore(root)
    assert damaged.read_bytes() == b"not a store" * 99
    assert lying.read_bytes() == b"nor a journal"
    assert _revision(root / _INSTANCE_STORE) == _RELEASED_REVISION
    assert not gone.parent.exists()


@pytest.mark.parametrize(
    ("index", "in_keyring"), [('["LEDGER_TOKEN"]', True), ("[]", False)]
)
async def test_secrets_in_the_system_keyring_are_not_claimed(
    tmp_path: Path, index: str, in_keyring: bool
) -> None:
    root = _released(tmp_path / "instance")
    (root / "secrets/keyring_index.json").write_text(index)
    await _start(root)

    backup = read_upgrade_backup(root)
    assert backup is not None
    assert backup.secrets_in_keyring is in_keyring
    limits = described_limits(root, backup)
    if in_keyring:
        assert limits is not None
        assert "keyring" in limits
        assert limits in backup_announcement(root, backup)
    else:
        assert limits is None


@contextmanager
def _closed(path: Path) -> Iterator[None]:
    """Nobody may read this file or list this folder."""

    mode = stat.S_IMODE(path.stat().st_mode)
    path.chmod(0)
    try:
        yield
    finally:
        path.chmod(mode)


async def test_a_file_that_cannot_be_backed_up_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _released(tmp_path / "instance")
    values = _stores(root)[1].parent / "python-values"
    closed = next(path for path in sorted(values.rglob("*")) if path.is_file())
    content = closed.read_bytes()
    link = os.link

    def no_second_name(source: Path, target: Path, **options: object) -> None:
        if Path(source) == closed:
            raise OSError(errno.EPERM, os.strerror(errno.EPERM))
        link(source, target, **options)

    inspection = inspect_instance_store_generation_sync(root)
    with monkeypatch.context() as patch, _closed(closed):
        patch.setattr(os, "link", no_second_name)
        backup = back_up_before_conversion(inspection, product_version=None)

    assert backup is not None
    assert backup.left_out == (closed.relative_to(root),)
    said = backup_announcement(root, backup)
    assert "1 file or folder" in said
    assert str(instance_upgrade_backup_root(root) / "manifest.json") in said
    held = instance_upgrade_backup_root(root) / "files" / closed.relative_to(root)
    assert held.parent.is_dir()
    assert not held.exists()
    restore_upgrade_backup(root)
    finish_upgrade_restore(root)
    assert closed.read_bytes() == content


async def test_an_unreadable_folder_is_named_and_does_not_stop_the_start(
    tmp_path: Path,
) -> None:
    root = _released(tmp_path / "instance")
    closed = _stores(root)[1].parent / "python-values"
    assert any(closed.iterdir())
    with _closed(closed):
        await _start(root)

    backup = read_upgrade_backup(root)
    assert backup is not None
    assert backup.left_out == (closed.relative_to(root),)
    assert backup.missing == ()
    limits = described_limits(root, backup)
    assert limits is not None
    assert "1 file or folder" in limits


async def test_an_unreadable_workspace_is_named_to_the_person(tmp_path: Path) -> None:
    root = _released(tmp_path / "instance")
    store = _stores(root)[1]
    with _closed(store):
        await _start(root)

    backup = read_upgrade_backup(root)
    assert backup is not None
    assert backup.missing is not None
    (missing,) = backup.missing
    assert sha256(missing.context_id.encode()).hexdigest() == store.parent.name
    said = backup_announcement(root, backup)
    assert missing.context_id in said
    assert missing.title is None or missing.title in said


async def test_an_unreadable_list_of_workspaces_is_not_an_empty_one(
    tmp_path: Path,
) -> None:
    root = _released(tmp_path / "instance")
    complete = root / _INSTANCE_STORE
    with closing(sqlite3.connect(complete)) as connection, connection:
        changed = connection.execute(
            "UPDATE actor_state_record SET payload_json = 'unreadable' "
            "WHERE partition = 'instance.context_directory_entry'"
        )
        assert changed.rowcount
    backup = back_up_before_conversion(
        inspect_instance_store_generation_sync(root), product_version=None
    )

    assert backup is not None
    assert backup.missing is None
    assert described_limits(root, backup) is not None


_WORKS_ON = execute_python_turn(
    "Keep more in the namespace.",
    "kept_since = {'rows': list(range(400))}\n"
    "class Later:\n    value = 7\n"
    "later = Later()\n"
    "await me.dashboard.send('kept')\n" + return_expression("kept_since"),
)


async def test_work_after_the_conversion_does_not_reach_the_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    fixture = _PERSISTED / "released_step_work_1/namespace_kinds"
    shutil.copytree(fixture / "instance", root)
    shutil.copytree(
        _PERSISTED / "released_secrets_1/instance/secrets", root / "secrets"
    )
    personal = ContextId(
        json.loads((fixture / "identities.json").read_text())["personal_id"]
    )
    await _start(root)
    held = _bytes_below(instance_upgrade_backup_root(root))
    assert {"secrets", "namespace", "python-values", "resources"} <= {
        part for name in held for part in Path(name).parts
    }
    before = _bytes_below(root)

    async with scripted_inference(root, monkeypatch, (_WORKS_ON,) * 2):
        async with open_lane_host(root) as host:
            bound = await host.http.patch(
                "/ui-api/v1/settings/instance/secrets/LEDGER_TOKEN",
                json={"decision": "bind", "value": "changed-since"},
                headers=headers("change-secret", "change-secret"),
            )
            assert bound.status_code == 200, bound.text
            for asks in ("Keep more.", "Keep it again."):
                view = await view_context(
                    host_server_state(host.app).services.runtime, personal
                )
                asked = len(view.inferences)
                await post_directed_message(host, personal, asks)
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=personal,
                    predicate=lambda state, asked=asked: len(state.inferences) > asked
                    and parked(state),
                    what="the Agent to keep more names",
                )

    after = _bytes_below(root)
    changed = {
        part
        for name in before.keys() | after.keys()
        if "superseded" not in name and before.get(name) != after.get(name)
        for part in Path(name).parts
    }
    assert {"secrets.json", "namespace"} <= changed
    now = _bytes_below(instance_upgrade_backup_root(root))
    assert {name: now.get(name) for name in held} == held


def _bytes_below(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


@pytest.mark.parametrize("by_update", [False, True])
async def test_a_store_the_disk_does_not_give_is_kept_where_it_lies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by_update: bool
) -> None:
    root = _released(tmp_path / "instance")
    stores = _held(root)
    unread = _stores(root)[1]
    connect, copyfile = sqlite3.connect, shutil.copyfile

    def unreadable(database: object, **options: object) -> sqlite3.Connection:
        if unread.parent.name not in str(database):
            return connect(database, **options)
        error = sqlite3.OperationalError("disk I/O error")
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR_READ
        raise error

    def failing(source: Path, target: Path, **options: object) -> Path:
        if Path(source) == unread:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return copyfile(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", unreadable)
        patch.setattr(shutil, "copyfile", failing)
        if by_update:
            await take_upgrade_snapshot(root, return_revision="0123456789abcdef")
        await _start(root)

    assert _revision(root / _INSTANCE_STORE) == PERSISTENCE_FORMAT_REVISION
    if by_update:
        restore_upgrade_snapshot(root)
    else:
        backup = read_upgrade_backup(root)
        assert backup is not None
        assert backup.damaged == (unread.relative_to(root),)
        restore_upgrade_backup(root)
        finish_upgrade_restore(root)
    assert _held(root) == stores


def _live_on(root: Path) -> tuple[Path, Path]:
    """What a person does after the upgrade: one workspace goes, one comes."""

    kept, deleted, *_rest = (store.parent for store in _stores(root)[1:])
    created = kept.with_name(sha256(b"created since").hexdigest())
    shutil.copytree(kept, created)
    (created / "workspace").mkdir(exist_ok=True)
    (created / "workspace/note.txt").write_text("written since")
    shutil.rmtree(deleted)
    changed = root / "secrets/changed"
    changed.write_text('{"kept": "since"}')
    changed.replace(root / "secrets/secrets.json")
    return created, deleted


async def test_going_back_sets_aside_what_came_since(tmp_path: Path) -> None:
    root = _released(tmp_path / "instance")
    stores, files = _held(root), _files(root)
    await _start(root)
    created, deleted = _live_on(root)

    aside = set_aside_root(root, restore_upgrade_backup(root))
    finish_upgrade_restore(root)

    assert _held(root) == stores
    after = _files(root)
    # Files of a deleted workspace are gone; its stored content is back.
    assert {name: after.get(name) for name in files if "/shared/" not in name} == {
        name: value for name, value in files.items() if "/shared/" not in name
    }
    assert deleted.is_dir()
    note = aside / "contexts" / created.name / "workspace/note.txt"
    assert note.read_text() == "written since"
    assert (aside / "secrets/secrets.json").read_text() == '{"kept": "since"}'
    retained = retained_upgrade_data(root)
    assert retained.backup is None
    assert retained.set_aside == (aside,)
    assert retained.size_bytes > 0


class _Killed(BaseException):
    """The process ends here; nothing of the call runs after it."""


def _ended_after(patch: pytest.MonkeyPatch, steps: int) -> None:
    """Let `steps` renames, links and removals happen, then end the call."""

    left = [steps]
    for name in ("replace", "link", "unlink"):
        happen = getattr(os, name)

        def step(*arguments: object, _happen=happen, **options: object) -> None:
            if not left[0]:
                raise _Killed
            left[0] -= 1
            _happen(*arguments, **options)

        patch.setattr(os, name, step)


def _cuts() -> Iterator[int]:
    steps = 0
    while True:
        yield steps
        steps += 1


async def test_going_back_is_finished_after_a_kill_at_any_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    converted = _released(tmp_path / "converted")
    stores = _held(converted)
    await _start(converted)
    _live_on(converted)
    present = _held(converted)
    refused = 0
    for steps in _cuts():
        root = tmp_path / f"cut-{steps}"
        shutil.copytree(converted, root)
        with monkeypatch.context() as patch:
            _ended_after(patch, steps)
            try:
                restore_upgrade_backup(root)
                ended = True
            except _Killed:
                ended = False
        restore = read_upgrade_restore(root)
        if restore is None:
            assert _held(root) == present, steps
        elif not restore.stores_restored:
            refused += 1
            with pytest.raises(UpgradeRestoreUnfinished):
                await _start(root)
        else:
            assert _held(root) == stores, steps

        aside = set_aside_root(root, restore_upgrade_backup(root))
        finish_upgrade_restore(root)

        assert _held(root) == stores, steps
        assert _held(aside) == present, steps
        assert not instance_upgrade_backup_root(root).exists()
        if ended:
            break
    assert refused > len(stores)


async def test_the_drive_holds_each_step_before_the_next_depends_on_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No test can cut the power; the order of the barriers is what protects."""

    root = _released(tmp_path / "instance")
    own = root / _INSTANCE_STORE
    done: list[str] = []
    sync = upgrade_backup.sync_to_drive
    publish_backup = upgrade_backup.publish_staged
    publish_store = publication.publish_staged
    replace = os.replace

    def synced(directory: Path) -> None:
        sync(directory)
        done.append("drive")

    def published(source: Path, target: Path, **options: object) -> None:
        publish_backup(source, target, **options)
        done.append("backup")

    def converted(source: Path, target: Path, **options: object) -> None:
        publish_store(source, target, **options)
        done.append("converted")

    def moved(source: Path, target: Path) -> None:
        replace(source, target)
        if Path(target).name == "domain.db":
            done.append("instance back" if Path(target) == own else "context back")

    with monkeypatch.context() as patch:
        patch.setattr(upgrade_backup, "sync_to_drive", synced)
        patch.setattr(upgrade_backup, "publish_staged", published)
        patch.setattr(publication, "publish_staged", converted)
        await _start(root)
        assert done[:4] == ["drive", "backup", "drive", "converted"]

        done.clear()
        patch.setattr(os, "replace", moved)
        restore_upgrade_backup(root)
    contexts = ["context back"] * (len(_stores(root)) - 1)
    assert done == ["drive", *contexts, "drive", "instance back", "drive"]


async def test_a_host_that_holds_the_instance_is_not_taken_back(
    tmp_path: Path,
) -> None:
    root = _released(tmp_path / "instance")
    async with _started(root):
        present = _held(root)
        with pytest.raises(InstanceLockUnavailable):
            restore_upgrade_backup(root)
        assert _held(root) == present
        assert read_upgrade_restore(root) is None
