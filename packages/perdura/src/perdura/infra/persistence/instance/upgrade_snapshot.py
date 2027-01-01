"""The copy of an Instance's stores a version switch takes before it changes anything.

A store upgrade rewrites only the canonical SQLite stores; content-addressed
resources are immutable and the Instance cache is re-derivable. The snapshot
therefore holds each canonical Instance and Context store and the observation
database, copied through the SQLite backup API under the Instance lock, beside
a manifest naming the checkout commit a failed switch returns to. A store SQLite
cannot copy is copied as it lies, and the manifest names it. It lives in
the reserved superseded subtree, which the generation gate does not walk. It ends
with its switch; the backup that stays after a conversion is `upgrade_backup`.
"""

from __future__ import annotations

import errno
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time
from uuid import uuid4

from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreInspection,
    inspect_instance_store_generation,
)
from perdura.infra.persistence.instance.store_layout import (
    DOMAIN_DB_NAME,
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
    UPGRADE_SNAPSHOT_STORES,
    instance_upgrade_snapshot_root,
    instance_upgrade_snapshot_staging_root,
    upgrade_snapshot_store,
)
from perdura.infra.persistence.message_log.schema import readonly_uri
from perdura.infra.persistence.message_log.store_publication import (
    reclaim_store_reservations,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
    read_instance_lock_holder,
)
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    publish_staged,
    staged_file,
    sync_directory,
    sync_path,
    write_bytes,
)
from pydantic import BaseModel, ConfigDict, field_validator

UPGRADE_SNAPSHOT_FORMAT_REVISION = 2
# v0.1.4 wrote the first revision, which has no damaged stores.
_READABLE_REVISIONS = frozenset({1, UPGRADE_SNAPSHOT_FORMAT_REVISION})
_MANIFEST_NAME = "manifest.json"
_FILE_PERMISSIONS = 0o600
# SQLite rebuilds it from the journal beside it.
_SHARED_MEMORY_SUFFIX = "-shm"
_PRIMARY_RESULT_CODE = 0xFF


class UpgradeSnapshotManifest(BaseModel):
    """What one snapshot holds and the commit a failed switch returns to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    format_revision: int
    return_revision: str
    taken_at: float
    stores: tuple[Path, ...]
    # Of those, the Context stores the version before could not read.
    damaged: tuple[Path, ...] = ()

    @field_validator("format_revision")
    @classmethod
    def _known_revision(cls, value: int) -> int:
        if value not in _READABLE_REVISIONS:
            raise ValueError(
                "UpgradeSnapshotManifest.format_revision: unsupported snapshot "
                f"format revision={value!r}"
            )
        return value

    @field_validator("stores")
    @classmethod
    def _relative_stores(cls, value: tuple[Path, ...]) -> tuple[Path, ...]:
        for store in value:
            if store.is_absolute() or ".." in store.parts:
                raise ValueError(
                    "UpgradeSnapshotManifest.stores: expected Instance-relative "
                    f"store paths; received store={store.as_posix()!r}"
                )
        return value


class UpgradeSnapshotExists(RuntimeError):
    """A snapshot of an unfinished version switch is still retained."""

    def __init__(self, manifest: UpgradeSnapshotManifest) -> None:
        self.manifest = manifest
        super().__init__(
            "take_upgrade_snapshot: an unfinished version switch retains its "
            f"snapshot; return_revision={manifest.return_revision!r}"
        )


def version_switch_holder(instance_root: Path) -> InstanceLockHolder:
    """Hold the Instance, and keep naming the version that last ran on it."""

    last = read_instance_lock_holder(instance_lock_path(instance_root))
    return InstanceLockHolder(
        pid=os.getpid(),
        started_at=time(),
        runtime_id=f"version-switch-{uuid4().hex}",
        product_version=None if last is None else last.product_version,
    )


def read_upgrade_snapshot(instance_root: Path) -> UpgradeSnapshotManifest | None:
    """Return the retained snapshot's manifest, or None when there is none."""

    manifest_path = instance_upgrade_snapshot_root(instance_root) / _MANIFEST_NAME
    try:
        payload = manifest_path.read_bytes()
    except FileNotFoundError:
        return None
    return UpgradeSnapshotManifest.model_validate_json(payload)


def copy_store(source: Path, target: Path) -> bool:
    """Copy one store; False when SQLite cannot read it and its bytes were copied."""

    ensure_directory(target.parent)
    try:
        with (
            closing(sqlite3.connect(readonly_uri(source), uri=True)) as reader,
            closing(sqlite3.connect(target)) as writer,
        ):
            reader.backup(writer)
    except sqlite3.DatabaseError as error:
        if not (is_damage(error) or _is_read_fault(error)):
            raise
        for suffix in ("", *SQLITE_JOURNAL_SIDECAR_SUFFIXES):
            copied = target.with_name(target.name + suffix)
            copied.unlink(missing_ok=True)
            lying = source.with_name(source.name + suffix)
            if suffix != _SHARED_MEMORY_SUFFIX and lying.is_file():
                _copy_bytes(lying, copied)
        return False
    target.chmod(_FILE_PERMISSIONS)
    sync_path(target)
    return True


def _copy_bytes(source: Path, target: Path) -> None:
    try:
        shutil.copyfile(source, target)
    except OSError as error:
        if error.errno != errno.EIO:
            raise
        # The disk does not give these bytes. A conversion replaces a store and
        # never writes into it, so a second name keeps what is there.
        target.unlink(missing_ok=True)
        os.link(source, target)
        return
    target.chmod(_FILE_PERMISSIONS)
    sync_path(target)


def _is_read_fault(error: sqlite3.DatabaseError) -> bool:
    """Whether the disk failed to give the bytes of a store."""

    return getattr(error, "sqlite_errorcode", None) in {
        sqlite3.SQLITE_IOERR_READ,
        sqlite3.SQLITE_IOERR_SHORT_READ,
    }


def is_damage(error: BaseException) -> bool:
    """Whether SQLite refused the bytes of a store, not the machine around it."""

    code = getattr(error, "sqlite_errorcode", None)
    return isinstance(code, int) and code & _PRIMARY_RESULT_CODE in {
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
    }


def store_paths(
    inspection: InstanceStoreInspection,
) -> tuple[tuple[Path, ...], frozenset[Path]]:
    """Every store of the Instance, and those of them the inspection calls damaged.

    Both are relative to the Instance, whose own store comes first.
    """

    root = inspection.instance_root
    damaged = frozenset(item.relative_path for item in inspection.diagnostics)
    readable = {
        (context / DOMAIN_DB_NAME).relative_to(root)
        for context in inspection.context_roots
    }
    own = (
        (inspection.instance_log_path.relative_to(root),)
        if inspection.instance_log_exists
        else ()
    )
    return (*own, *sorted(readable | damaged)), damaged


async def take_upgrade_snapshot(
    instance_root: Path, *, return_revision: str
) -> UpgradeSnapshotManifest:
    """Copy every store an upgrade may rewrite while no Host holds the Instance.

    Raises InstanceLockUnavailable while a Host holds the Instance and
    UpgradeSnapshotExists while an earlier snapshot is retained.
    """

    retained = read_upgrade_snapshot(instance_root)
    if retained is not None:
        raise UpgradeSnapshotExists(retained)
    snapshot_root = instance_upgrade_snapshot_root(instance_root)
    staging_root = instance_upgrade_snapshot_staging_root(instance_root)
    with InstanceLock(
        path=instance_lock_path(instance_root),
        holder=version_switch_holder(instance_root),
    ):
        stores: tuple[Path, ...] = ()
        damaged: frozenset[Path] = frozenset()
        if instance_root.exists():
            reclaim_store_reservations(instance_root)
            inspection = await inspect_instance_store_generation(instance_root)
            stores, damaged = store_paths(inspection)
        shutil.rmtree(staging_root, ignore_errors=True)
        ensure_directory(staging_root / UPGRADE_SNAPSHOT_STORES)
        for store in stores:
            if not copy_store(
                instance_root / store, staging_root / UPGRADE_SNAPSHOT_STORES / store
            ):
                damaged |= {store}
        manifest = UpgradeSnapshotManifest(
            format_revision=UPGRADE_SNAPSHOT_FORMAT_REVISION,
            return_revision=return_revision,
            taken_at=time(),
            stores=stores,
            damaged=tuple(sorted(damaged)),
        )
        write_bytes(
            staging_root / _MANIFEST_NAME,
            manifest.model_dump_json().encode("utf-8"),
            permissions=_FILE_PERMISSIONS,
            mode=PublicationMode.EXCLUSIVE,
        )
        sync_directory(staging_root)
        publish_staged(staging_root, snapshot_root, mode=PublicationMode.REPLACE)
    return manifest


def restore_upgrade_snapshot(instance_root: Path) -> UpgradeSnapshotManifest:
    """Return every snapshot store to its copied bytes; the snapshot is kept.

    Each store's journal sidecars are removed before its copy replaces it, so
    an interrupted restore never pairs a restored store with a newer WAL, and
    repeating the restore completes it.
    """

    manifest = read_upgrade_snapshot(instance_root)
    if manifest is None:
        raise FileNotFoundError(
            "restore_upgrade_snapshot: no retained snapshot; "
            f"instance_root={str(instance_root)!r}"
        )
    with InstanceLock(
        path=instance_lock_path(instance_root),
        holder=version_switch_holder(instance_root),
    ):
        for store in manifest.stores:
            target = instance_root / store
            copied = upgrade_snapshot_store(instance_root, store)
            if target.is_file() and os.path.samefile(copied, target):
                # The disk did not give its bytes, so no version replaced it.
                continue
            ensure_directory(target.parent)
            for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES:
                target.with_name(target.name + suffix).unlink(missing_ok=True)
            for suffix in ("", *SQLITE_JOURNAL_SIDECAR_SUFFIXES):
                source = copied.with_name(copied.name + suffix)
                if not source.is_file():
                    continue
                with (
                    source.open("rb") as reader,
                    staged_file(
                        target.with_name(target.name + suffix),
                        permissions=_FILE_PERMISSIONS,
                        mode=PublicationMode.REPLACE,
                    ) as stream,
                ):
                    shutil.copyfileobj(reader, stream)
    return manifest


def discard_upgrade_snapshot(instance_root: Path) -> None:
    """Remove a snapshot whose switch is confirmed or restored."""

    snapshot_root = instance_upgrade_snapshot_root(instance_root)
    shutil.rmtree(snapshot_root)
    sync_directory(snapshot_root.parent)


__all__ = [
    "UPGRADE_SNAPSHOT_FORMAT_REVISION",
    "UpgradeSnapshotExists",
    "UpgradeSnapshotManifest",
    "copy_store",
    "discard_upgrade_snapshot",
    "is_damage",
    "read_upgrade_snapshot",
    "restore_upgrade_snapshot",
    "store_paths",
    "take_upgrade_snapshot",
    "version_switch_holder",
]
