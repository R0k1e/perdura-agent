"""The Instance as it was before its stores were last converted, and the way back.

A start that would convert the stores backs the Instance up first, under the
lock it holds, whichever way the version was installed. The upgrade publishes
the Instance store before any other, so a conversion begins exactly when that
store is of an older format: a start that goes on with a conversion another one
began takes no backup, and the one it began with stays.

The backup holds a copy of every store, and links to the files a converted
Instance may remove or replace while the older version still reads them: stored
content, values, namespaces and secrets. Each of these files is published whole
and replaced, never written in place, so work on the converted Instance does not
reach the backup. Files in workspaces are not part of it, and the manifest names
what could not be read. While `perdura update` switches the
version, its snapshot already holds the same stores; the backup links to those
instead of copying them again. The two stay apart because they answer different
questions: the snapshot undoes a failed switch whatever that did, the backup undoes
a conversion. Only the version that converts knows which files it replaces, so that
version takes the backup, not the one that runs the update.

It stays until the next conversion has completed its own backup or a person
removes it. Going back moves the stores of the backup into place and sets the
present ones aside, with every workspace created since. A journal names a
restore under way: until every store is back no Host starts, and the next call
goes on where the last one stopped.
"""

from __future__ import annotations

import errno
import fcntl
import filecmp
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from time import localtime, strftime, time

from loguru import logger
from perdura.infra.config.paths import KEYRING_INDEX_FILENAME, instance_secrets_dir
from perdura.infra.persistence.context.layout import (
    context_store_path,
    is_context_store_directory,
)
from perdura.infra.persistence.instance.generation_gate import InstanceStoreInspection
from perdura.infra.persistence.instance.store_layout import (
    DOMAIN_DB_NAME,
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
    UPGRADE_SNAPSHOT_STORES,
    instance_contexts_root,
    instance_message_log_path,
    instance_resources_root,
    instance_superseded_root,
    instance_upgrade_backup_retired_root,
    instance_upgrade_backup_root,
    instance_upgrade_backup_staging_root,
    upgrade_snapshot_store,
)
from perdura.infra.persistence.instance.upgrade_progress import (
    tell_upgrade_progress,
)
from perdura.infra.persistence.instance.upgrade_snapshot import (
    UpgradeSnapshotManifest,
    copy_store,
    read_upgrade_snapshot,
    store_paths,
    version_switch_holder,
)
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.persistence.message_log.schema import (
    read_store_generation,
    readonly_uri,
)
from perdura.infra.runtime.instance_lock import InstanceLock, instance_lock_path
from perdura.kernel.instance.context_provisioning import (
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.rows import CONTEXT
from perdura.kernel.messaging.message_log import LegacyRuntimeStateDetected
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    publish_staged,
    sync_directory,
    sync_path,
    write_bytes,
)
from perdura.primitive.identities import ContextId, LogPosition
from pydantic import BaseModel, ConfigDict

UPGRADE_BACKUP_FORMAT_REVISION = 1
_MANIFEST_NAME = "manifest.json"
_FILES = "files"
_ANNOUNCED = "announced"
_LATER_SWITCH = "later-switch"
_JOURNAL_NAME = "restore.json"
_SET_ASIDE_PREFIX = "set-aside-"
_FILE_PERMISSIONS = 0o600
_PRIVATE_DIRECTORY = 0o700
_STORE_SUFFIXES = ("", *SQLITE_JOURNAL_SIDECAR_SUFFIXES)
# Directories of a Context whose files a converted Instance may remove.
_CONTEXT_DIRECTORIES = ("resources", "python-values", "namespace")
# Where v0.1.4 kept the Context directory.
_RELEASED_DIRECTORY_PARTITION = "instance.context_directory_entry"


class MissingContext(BaseModel):
    """A Context the Instance records whose store the backup does not hold."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: str
    title: str | None


class UpgradeBackupManifest(BaseModel):
    """What one backup holds, and what was not there to be copied."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    format_revision: int = UPGRADE_BACKUP_FORMAT_REVISION
    # The checkout commit `perdura update` came from; a direct start knows none.
    return_revision: str | None
    # The version that last held the Instance, where its lock file names one.
    product_version: str | None
    store_format: int
    taken_at: float
    stores: tuple[Path, ...]
    damaged: tuple[Path, ...]
    # Contexts whose store was not there or not readable; None when the list of
    # Contexts itself could not be read.
    missing: tuple[MissingContext, ...] | None
    # Files and folders that could not be read or linked, below the Instance.
    left_out: tuple[Path, ...]
    # The system keyring holds secrets of this Instance; no backup reaches them.
    secrets_in_keyring: bool
    context_directories: tuple[str, ...]


class UpgradeRestore(BaseModel):
    """A return to the backup under way."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    set_aside: str
    backup: UpgradeBackupManifest
    stores_restored: bool = False


class RetainedUpgradeData(BaseModel):
    """What the way back takes on disk, for a person who decides to remove it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    backup: UpgradeBackupManifest | None
    set_aside: tuple[Path, ...]
    size_bytes: int


class UpgradeStartRefused(RuntimeError):
    """No Host opens the Instance; the message tells a person what to do."""

    code: str


class UpgradeBackupFailed(UpgradeStartRefused):
    """The Instance could not be backed up, so nothing of it was converted."""

    code = "INSTANCE_NOT_BACKED_UP"


class UpgradeRestoreUnfinished(UpgradeStartRefused):
    """A return to the backup stopped half way."""

    code = "INSTANCE_RESTORE_UNFINISHED"

    def __init__(self) -> None:
        super().__init__(
            "Going back to the backup of this Instance did not finish. Run "
            "`perdura update --rollback` to finish it, then start Perdura."
        )


def described_version(manifest: UpgradeBackupManifest) -> str:
    if manifest.product_version is not None:
        return f"Perdura {manifest.product_version}"
    if manifest.return_revision is not None:
        return f"commit {manifest.return_revision[:12]}"
    return f"an earlier version (store format {manifest.store_format})"


def described_time(manifest: UpgradeBackupManifest) -> str:
    return strftime("%Y-%m-%d %H:%M", localtime(manifest.taken_at))


def described_contents(instance_root: Path, manifest: UpgradeBackupManifest) -> str:
    """What the backup holds, and in one sentence what it does not."""

    stored = (
        "settings and values"
        if manifest.secrets_in_keyring
        else "settings, values and secrets"
    )
    held = (
        f"It holds the stored conversations, {stored} of the Instance, so keep it as "
        "safe. Files in workspaces are not in it; they stay where they are."
    )
    limits = described_limits(instance_root, manifest)
    return held if limits is None else f"{held} {limits}"


def described_limits(
    instance_root: Path, manifest: UpgradeBackupManifest
) -> str | None:
    """What does not come back with this backup, or None when all of it does."""

    limits = [
        *(
            (
                "Secrets kept in the system keyring are not in the backup: one "
                "replaced or removed since then does not come back.",
            )
            if manifest.secrets_in_keyring
            else ()
        ),
        *_described_gaps(instance_root, manifest),
    ]
    return " ".join(limits) if limits else None


def described_context(context: MissingContext) -> str:
    if context.title is None:
        return context.context_id
    return f"{' '.join(context.title.split())} ({context.context_id})"


def _described_gaps(
    instance_root: Path, manifest: UpgradeBackupManifest
) -> tuple[str, ...]:
    """What could not be read, in one sentence; nothing when all of it could."""

    gaps: list[str] = []
    if manifest.left_out:
        count = len(manifest.left_out)
        gaps.append(
            f"{count} {'file or folder' if count == 1 else 'files or folders'} that "
            "could not be read, listed in "
            f"{instance_upgrade_backup_root(instance_root) / _MANIFEST_NAME}"
        )
    if manifest.missing:
        names = ", ".join(map(described_context, manifest.missing))
        gaps.append(f"workspaces whose store was missing or could not be read: {names}")
    if manifest.missing is None:
        gaps.append(
            "possibly some workspaces: the list of workspaces could not be read, so "
            "nobody can tell which are missing"
        )
    if not gaps:
        return ()
    return (
        f"The backup is incomplete. It lacks {'; and '.join(gaps)}. "
        "What it lacks does not come back.",
    )


def described_size(size_bytes: int) -> str:
    if size_bytes >= 1_000_000_000:
        return f"{size_bytes / 1_000_000_000:.1f} GB"
    return f"{max(size_bytes, 100_000) / 1_000_000:.1f} MB"


def read_upgrade_backup(instance_root: Path) -> UpgradeBackupManifest | None:
    """The manifest of the retained backup, or None when there is none."""

    path = instance_upgrade_backup_root(instance_root) / _MANIFEST_NAME
    try:
        return UpgradeBackupManifest.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return None


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def back_up_before_conversion(
    inspection: InstanceStoreInspection,
    *,
    product_version: str | None,
    free_bytes: Callable[[Path], int] = _free_bytes,
) -> UpgradeBackupManifest | None:
    """Back the Instance up if this start begins a conversion; else do nothing.

    The caller holds the Instance lock. A failure raises UpgradeBackupFailed and
    leaves every store and an earlier backup as they were.
    """

    if not _conversion_begins(inspection):
        return None
    root = inspection.instance_root
    staging = instance_upgrade_backup_staging_root(root)
    try:
        manifest = _publish_backup(
            inspection, staging, product_version=product_version, free_bytes=free_bytes
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        shutil.rmtree(staging, ignore_errors=True)
        cause = (
            "the disk is full"
            if _is_disk_full(error)
            else (getattr(error, "strerror", None) or str(error))
        )
        raise UpgradeBackupFailed(
            "Perdura did not start: it has to back this Instance up before it "
            f"stores it in a new format, and the backup failed ({cause}). Resolve "
            "that and start again. Nothing was changed, and the version used "
            "before still opens the Instance."
        ) from error
    logger.info(
        "upgrade_backup: backed the Instance up before converting its stores; "
        "stores={} damaged={!r} missing={!r}",
        len(manifest.stores),
        tuple(store.as_posix() for store in manifest.damaged),
        None
        if manifest.missing is None
        else tuple(context.context_id for context in manifest.missing),
    )
    if manifest.left_out:
        logger.warning(
            "upgrade_backup: could not be read and is not backed up; paths={!r}",
            tuple(path.as_posix() for path in manifest.left_out),
        )
    return manifest


def _is_disk_full(error: BaseException) -> bool:
    return (isinstance(error, OSError) and error.errno == errno.ENOSPC) or getattr(
        error, "sqlite_errorcode", None
    ) == sqlite3.SQLITE_FULL


def _conversion_begins(inspection: InstanceStoreInspection) -> bool:
    stores = (
        (inspection.instance_log_path,)
        if inspection.instance_log_exists
        else tuple(root / DOMAIN_DB_NAME for root in inspection.context_roots)
    )
    return any(plan_message_log_generation(store).steps for store in stores)


def conversion_is_due(instance_root: Path) -> bool:
    """Whether the Instance store is of an older format."""

    store = instance_message_log_path(instance_root)
    return store.is_file() and bool(plan_message_log_generation(store).steps)


def _publish_backup(
    inspection: InstanceStoreInspection,
    staging: Path,
    *,
    product_version: str | None,
    free_bytes: Callable[[Path], int],
) -> UpgradeBackupManifest:
    root = inspection.instance_root
    stores, damaged = store_paths(inspection)
    snapshot = read_upgrade_snapshot(root)
    unread = {store for store in stores if not _is_readable(root / store)}
    if not inspection.instance_log_exists or stores[0] not in unread:
        stores = tuple(store for store in stores if store not in unread)
    missing = _missing_contexts(root, stores)
    named = {
        context_store_path(root, ContextId(context.context_id)).relative_to(root)
        for context in missing or ()
    }
    left_out = unread.difference(stores, named)
    held = {
        store for store in stores if _snapshot_holds(root, snapshot, store, damaged)
    }
    _require_space(root, stores, held, free_bytes)
    ensure_directory(staging)
    staging.chmod(_PRIVATE_DIRECTORY)
    for position, store in enumerate(stores):
        tell_upgrade_progress(
            "backing this Instance up before it is converted", position, len(stores)
        )
        target = staging / UPGRADE_SNAPSHOT_STORES / store
        if store in held:
            ensure_directory(target.parent)
            _link(upgrade_snapshot_store(root, store), target)
        elif not copy_store(root / store, target):
            damaged |= {store}
    removable, unlisted = _removable_files(root)
    left_out |= unlisted
    for path in removable:
        target = staging / _FILES / path.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            _link(path, target)
            sync_path(target)
        except (FileNotFoundError, PermissionError):
            target.unlink(missing_ok=True)
            left_out.add(path.relative_to(root))
    manifest = UpgradeBackupManifest(
        return_revision=None if snapshot is None else snapshot.return_revision,
        product_version=product_version,
        store_format=read_store_generation(root / stores[0]),
        taken_at=time(),
        stores=stores,
        damaged=tuple(sorted(damaged.intersection(stores))),
        missing=missing,
        left_out=tuple(sorted(left_out)),
        secrets_in_keyring=_keeps_secrets_in_keyring(root),
        context_directories=tuple(
            sorted(path.name for path in _context_directories(root))
        ),
    )
    write_bytes(
        staging / _MANIFEST_NAME,
        manifest.model_dump_json().encode("utf-8"),
        permissions=_FILE_PERMISSIONS,
        mode=PublicationMode.EXCLUSIVE,
    )
    for directory, _names, _files in os.walk(staging, topdown=False):
        sync_directory(Path(directory))
    sync_to_drive(staging)
    discard_upgrade_backup(root)
    publish_staged(
        staging, instance_upgrade_backup_root(root), mode=PublicationMode.REPLACE
    )
    # The person went on instead of finishing a return whose stores were back.
    _journal_path(root).unlink(missing_ok=True)
    sync_directory(instance_superseded_root(root))
    # The conversion begins next: a power loss may not keep it and lose this.
    sync_to_drive(instance_superseded_root(root))
    return manifest


def sync_to_drive(directory: Path) -> None:
    """Return once the drive holds everything synchronized so far.

    On macOS `fsync` hands bytes to the cache of the drive, which may write
    them in another order; this empties that cache, for all files at once.
    """

    descriptor = os.open(directory, os.O_RDONLY)
    try:
        full = getattr(fcntl, "F_FULLFSYNC", None)
        if full is None:
            os.fsync(descriptor)
            return
        try:
            fcntl.fcntl(descriptor, full)
        except OSError as error:
            if error.errno not in {errno.ENOTSUP, errno.EINVAL, errno.ENOTTY}:
                raise
            # A volume without this request, such as a network share.
            os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _is_readable(store: Path) -> bool:
    try:
        with store.open("rb"):
            return True
    except PermissionError:
        return False


def _snapshot_holds(
    root: Path,
    snapshot: UpgradeSnapshotManifest | None,
    store: Path,
    damaged: frozenset[Path],
) -> bool:
    """Whether the snapshot of a running switch still equals this store."""

    if snapshot is None or store not in snapshot.stores or store in damaged:
        return False
    source = root / store
    journal = source.with_name(source.name + "-wal")
    written = [source.stat().st_mtime]
    if journal.is_file() and journal.stat().st_size:
        written.append(journal.stat().st_mtime)
    return max(written) <= snapshot.taken_at


def _require_space(
    root: Path,
    stores: tuple[Path, ...],
    held: set[Path],
    free_bytes: Callable[[Path], int],
) -> None:
    sizes = {store: _store_bytes(root / store) for store in stores}
    # The upgrade of each store then writes a new one beside a copy of the old.
    needed = sum(size for store, size in sizes.items() if store not in held) + 2 * max(
        sizes.values()
    )
    free = free_bytes(root)
    if free < needed:
        raise UpgradeBackupFailed(
            "Perdura did not start: it has to back this Instance up before it "
            f"stores it in a new format, which needs {described_size(needed)} of "
            f"free disk space at {root}, and {described_size(free)} is free. Free "
            "some space and start again. Nothing was changed, and the version used "
            "before still opens the Instance."
        )


def _store_bytes(store: Path) -> int:
    return sum(
        path.stat().st_size
        for path in (store.with_name(store.name + suffix) for suffix in _STORE_SUFFIXES)
        if path.is_file()
    )


def _link(source: Path, target: Path) -> None:
    try:
        os.link(source, target, follow_symlinks=False)
    except OSError as error:
        if error.errno not in {
            errno.EPERM,
            errno.ENOTSUP,
            errno.EOPNOTSUPP,
            errno.EMLINK,
            errno.EXDEV,
        }:
            raise
        shutil.copy2(source, target)


def _context_directories(root: Path) -> tuple[Path, ...]:
    contexts = instance_contexts_root(root)
    if not contexts.is_dir():
        return ()
    return tuple(
        path
        for path in contexts.iterdir()
        if is_context_store_directory(root, path)
        and path.is_dir()
        and not path.is_symlink()
    )


def _removable_files(root: Path) -> tuple[tuple[Path, ...], set[Path]]:
    """The published files a converted Instance may remove or replace.

    Beside them, relative to the Instance, whatever stands there and cannot be
    listed or is no plain file.
    """

    published: list[Path] = []
    unlisted: set[Path] = set()

    def unread(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            unlisted.add(Path(error.filename).relative_to(root))

    for directory in (
        instance_resources_root(root),
        instance_secrets_dir(root),
        *(
            context / name
            for context in _context_directories(root)
            for name in _CONTEXT_DIRECTORIES
        ),
    ):
        if os.path.islink(directory):
            unlisted.add(directory.relative_to(root))
            continue
        for current, names, files in os.walk(directory, onerror=unread):
            # What a writer has not published yet, and locks, belong to no version.
            names[:] = [name for name in names if not name.startswith(".")]
            for name in (*names, *files):
                path = Path(current) / name
                if name.startswith(".") or name.endswith(".lock"):
                    continue
                try:
                    kind = path.lstat().st_mode
                except PermissionError as error:
                    unread(error)
                    continue
                if stat.S_ISREG(kind):
                    published.append(path)
                elif not stat.S_ISDIR(kind):
                    unlisted.add(path.relative_to(root))
    return tuple(published), unlisted


def _keeps_secrets_in_keyring(root: Path) -> bool:
    """Whether the index beside the keyring names a secret."""

    try:
        names = (instance_secrets_dir(root) / KEYRING_INDEX_FILENAME).read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        # It is there, so the keyring is in use; the copy names it as left out.
        return True
    return names.strip() != b"[]"


def _missing_contexts(
    root: Path, stores: tuple[Path, ...]
) -> tuple[MissingContext, ...] | None:
    """The Contexts the Instance records as present whose store is not copied."""

    own = instance_message_log_path(root)
    if not own.is_file():
        return None
    try:
        entries = _recorded_contexts(own)
    except (ValueError, sqlite3.DatabaseError) as error:
        logger.warning("upgrade_backup: the Context directory is unread; {}", error)
        return None
    present = {ContextProvisioningPhase.INTENT, ContextProvisioningPhase.READY}
    return tuple(
        MissingContext(
            context_id=str(entry.intent.context_id), title=entry.intent.title
        )
        for entry in sorted(entries, key=lambda entry: str(entry.intent.context_id))
        if entry.phase in present
        and context_store_path(root, entry.intent.context_id).relative_to(root)
        not in stores
    )


def _recorded_contexts(store: Path) -> tuple[ContextDirectoryEntry, ...]:
    with closing(sqlite3.connect(readonly_uri(store), uri=True)) as connection:
        released = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'actor_state_record'"
        ).fetchone()
        recorded = (
            RowReader(SQLiteRows(connection, LogPosition(0))).all(CONTEXT)
            if released is None
            else tuple(
                CONTEXT.decode(str(key), unpack_record_payload(payload))
                for key, payload in connection.execute(
                    "SELECT record_key, payload_json FROM actor_state_record "
                    "WHERE partition = ?",
                    (_RELEASED_DIRECTORY_PARTITION,),
                )
            )
        )
    return tuple(
        entry for entry in recorded if isinstance(entry, ContextDirectoryEntry)
    )


def discard_upgrade_backup(instance_root: Path) -> None:
    """Remove the backup, if there is one."""

    backup = instance_upgrade_backup_root(instance_root)
    if not backup.exists():
        return
    retired = instance_upgrade_backup_retired_root(instance_root)
    shutil.rmtree(retired, ignore_errors=True)
    # One rename ends the backup; a kill below leaves garbage a start reclaims.
    os.replace(backup, retired)
    sync_directory(backup.parent)
    shutil.rmtree(retired)


def forget_return_revision(
    instance_root: Path, backup: UpgradeBackupManifest
) -> UpgradeBackupManifest:
    """The commit the switch left is the version that converted the stores."""

    corrected = backup.model_copy(update={"return_revision": None})
    write_bytes(
        instance_upgrade_backup_root(instance_root) / _MANIFEST_NAME,
        corrected.model_dump_json().encode("utf-8"),
        permissions=_FILE_PERMISSIONS,
        mode=PublicationMode.REPLACE,
    )
    return corrected


def unannounced_backup(instance_root: Path) -> UpgradeBackupManifest | None:
    """The retained backup nobody was told about yet."""

    backup = instance_upgrade_backup_root(instance_root)
    if not backup.is_dir() or (backup / _ANNOUNCED).exists():
        return None
    return read_upgrade_backup(instance_root)


def mark_backup_announced(instance_root: Path) -> None:
    (instance_upgrade_backup_root(instance_root) / _ANNOUNCED).touch()


def backup_announcement(instance_root: Path, manifest: UpgradeBackupManifest) -> str:
    return (
        "Before this version converted your Instance it was backed up, as "
        f"{described_version(manifest)} left it, in "
        f"{instance_upgrade_backup_root(instance_root)}. "
        f"{described_contents(instance_root, manifest)} To go back: perdura update "
        "--rollback. To remove it: perdura update --remove-backup."
    )


def note_later_switch(instance_root: Path) -> None:
    """A version was installed since that reads the converted stores."""

    (instance_upgrade_backup_root(instance_root) / _LATER_SWITCH).touch()


def forget_later_switch(instance_root: Path) -> None:
    (instance_upgrade_backup_root(instance_root) / _LATER_SWITCH).unlink(
        missing_ok=True
    )


def later_switch_noted(instance_root: Path) -> bool:
    """Whether the version before this one is newer than the backup."""

    return (instance_upgrade_backup_root(instance_root) / _LATER_SWITCH).exists()


def _journal_path(instance_root: Path) -> Path:
    return instance_superseded_root(instance_root) / _JOURNAL_NAME


def read_upgrade_restore(instance_root: Path) -> UpgradeRestore | None:
    """The return to the backup that did not finish, if there is one."""

    try:
        encoded = _journal_path(instance_root).read_bytes()
    except FileNotFoundError:
        return None
    return UpgradeRestore.model_validate_json(encoded)


def refuse_unfinished_restore(instance_root: Path) -> None:
    restore = read_upgrade_restore(instance_root)
    if restore is not None and not restore.stores_restored:
        raise UpgradeRestoreUnfinished


def _write_journal(instance_root: Path, restore: UpgradeRestore) -> None:
    write_bytes(
        _journal_path(instance_root),
        restore.model_dump_json().encode("utf-8"),
        permissions=_FILE_PERMISSIONS,
        mode=PublicationMode.REPLACE,
    )


def set_aside_root(instance_root: Path, restore: UpgradeRestore) -> Path:
    """Where this return puts the stores it replaces."""

    return instance_superseded_root(instance_root) / restore.set_aside


def restore_upgrade_backup(instance_root: Path) -> UpgradeRestore:
    """Return the Instance to its backup, or go on with a return that stopped.

    Raises InstanceLockUnavailable while a Host holds the Instance. The journal
    stays until `finish_upgrade_restore`, so whatever has to follow the stores
    is finished by the next call too.
    """

    with InstanceLock(
        path=instance_lock_path(instance_root),
        holder=version_switch_holder(instance_root),
    ):
        restore = read_upgrade_restore(instance_root)
        if restore is None:
            backup = read_upgrade_backup(instance_root)
            if backup is None:
                raise FileNotFoundError(
                    "restore_upgrade_backup: no backup; "
                    f"instance_root={str(instance_root)!r}"
                )
            restore = UpgradeRestore(
                set_aside=_SET_ASIDE_PREFIX + strftime("%Y%m%d-%H%M%S"), backup=backup
            )
            _write_journal(instance_root, restore)
        if not restore.stores_restored:
            sync_to_drive(instance_superseded_root(instance_root))
            _restore_stores(instance_root, restore)
            sync_to_drive(instance_root)
            restore = restore.model_copy(update={"stores_restored": True})
            _write_journal(instance_root, restore)
        discard_upgrade_backup(instance_root)
    return restore


def _restore_stores(root: Path, restore: UpgradeRestore) -> None:
    """Every step finds what an earlier call already did and leaves it."""

    aside = set_aside_root(root, restore)
    ensure_directory(aside)
    aside.chmod(_PRIVATE_DIRECTORY)
    _set_later_contexts_aside(root, aside, restore.backup)
    _restore_files(root, aside)
    # Last, so that the older version refuses an Instance half way back.
    own = instance_message_log_path(root).relative_to(root)
    for store in sorted(restore.backup.stores, key=lambda store: store == own):
        if store == own:
            sync_to_drive(root)
        _restore_store(root, aside, store)


def finish_upgrade_restore(instance_root: Path) -> None:
    _journal_path(instance_root).unlink(missing_ok=True)
    sync_directory(instance_superseded_root(instance_root))


def _set_later_contexts_aside(
    root: Path, aside: Path, backup: UpgradeBackupManifest
) -> None:
    """Move what the older version does not know: it refuses a newer store."""

    for directory in _context_directories(root):
        relative = directory.relative_to(root)
        if directory.name not in backup.context_directories:
            target = aside / relative
            ensure_directory(target.parent)
            os.replace(directory, target)
            sync_directory(target.parent)
            sync_directory(directory.parent)
        elif relative / DOMAIN_DB_NAME not in backup.stores and _is_newer(
            directory / DOMAIN_DB_NAME, backup.store_format
        ):
            # Its store was missing then and was made since.
            _keep_aside(root, aside, relative / DOMAIN_DB_NAME)
            for suffix in reversed(_STORE_SUFFIXES):
                (directory / (DOMAIN_DB_NAME + suffix)).unlink(missing_ok=True)


def _is_newer(store: Path, store_format: int) -> bool:
    try:
        return store.is_file() and read_store_generation(store) > store_format
    except LegacyRuntimeStateDetected:
        return False


def _keep_aside(root: Path, aside: Path, store: Path) -> None:
    """Give the present family of one store a second name in the set-aside copy."""

    for suffix in _STORE_SUFFIXES:
        present = root / store.with_name(store.name + suffix)
        kept = aside / store.with_name(store.name + suffix)
        if present.is_file() and not kept.exists():
            ensure_directory(kept.parent)
            _link(present, kept)
            sync_directory(kept.parent)


def _restore_store(root: Path, aside: Path, store: Path) -> None:
    target = root / store
    saved = instance_upgrade_backup_root(root) / UPGRADE_SNAPSHOT_STORES / store
    if saved.is_file():
        _keep_aside(root, aside, store)
        ensure_directory(target.parent)
        for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES:
            target.with_name(target.name + suffix).unlink(missing_ok=True)
        os.replace(saved, target)
    # Only a store copied as it lay has a journal of its own.
    for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES:
        journal = saved.with_name(saved.name + suffix)
        if journal.is_file():
            os.replace(journal, target.with_name(target.name + suffix))
    if target.parent.is_dir():
        sync_directory(target.parent)


def _restore_files(root: Path, aside: Path) -> None:
    files = instance_upgrade_backup_root(root) / _FILES
    for current, _names, names in os.walk(files):
        for name in names:
            saved = Path(current) / name
            relative = saved.relative_to(files)
            target = root / relative
            if not target.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
            elif not os.path.samefile(saved, target) and not filecmp.cmp(
                saved, target, shallow=False
            ):
                kept = aside / relative
                if not kept.exists():
                    ensure_directory(kept.parent)
                    _link(target, kept)
                    sync_path(kept)
                    sync_directory(kept.parent)
            if target.exists() and os.path.samefile(saved, target):
                # Renaming one name of a file onto another leaves both.
                saved.unlink()
            else:
                os.replace(saved, target)
            sync_directory(target.parent)


def retained_upgrade_data(instance_root: Path) -> RetainedUpgradeData:
    backup = instance_upgrade_backup_root(instance_root)
    superseded = instance_superseded_root(instance_root)
    aside = (
        tuple(
            sorted(
                path
                for path in superseded.iterdir()
                if path.name.startswith(_SET_ASIDE_PREFIX) and path.is_dir()
            )
        )
        if superseded.is_dir()
        else ()
    )
    return RetainedUpgradeData(
        backup=read_upgrade_backup(instance_root),
        set_aside=aside,
        size_bytes=sum(_own_bytes(directory) for directory in (backup, *aside)),
    )


def _own_bytes(directory: Path) -> int:
    """What removing `directory` frees: a file the Instance still has frees none."""

    total = 0
    for current, _names, files in os.walk(directory):
        for name in files:
            metadata = (Path(current) / name).lstat()
            if metadata.st_nlink == 1:
                total += metadata.st_size
    return total


def remove_upgrade_data(instance_root: Path) -> None:
    """Remove the backup and every set-aside copy a person no longer wants."""

    for directory in retained_upgrade_data(instance_root).set_aside:
        shutil.rmtree(directory)
    discard_upgrade_backup(instance_root)


__all__ = [
    "MissingContext",
    "RetainedUpgradeData",
    "UpgradeBackupFailed",
    "UpgradeBackupManifest",
    "UpgradeRestore",
    "UpgradeRestoreUnfinished",
    "UpgradeStartRefused",
    "back_up_before_conversion",
    "backup_announcement",
    "conversion_is_due",
    "described_contents",
    "described_context",
    "described_limits",
    "described_size",
    "described_time",
    "described_version",
    "discard_upgrade_backup",
    "finish_upgrade_restore",
    "forget_later_switch",
    "forget_return_revision",
    "later_switch_noted",
    "mark_backup_announced",
    "note_later_switch",
    "read_upgrade_backup",
    "read_upgrade_restore",
    "refuse_unfinished_restore",
    "remove_upgrade_data",
    "restore_upgrade_backup",
    "retained_upgrade_data",
    "set_aside_root",
    "sync_to_drive",
    "unannounced_backup",
]
