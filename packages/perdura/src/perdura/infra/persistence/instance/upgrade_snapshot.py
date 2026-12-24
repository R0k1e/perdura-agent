"""The copy of an Instance's stores a version switch takes before it changes anything.

A store upgrade rewrites only the canonical SQLite stores; content-addressed
resources are immutable and the Instance cache is re-derivable. The snapshot
therefore holds each canonical Instance and Context store and the observation
database, copied through the SQLite backup API under the Instance lock, beside
a manifest naming the checkout commit a failed switch returns to. It lives in
the reserved superseded subtree, which the generation gate does not walk.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time
from uuid import uuid4

from perdura.infra.persistence.instance.generation_gate import (
    inspect_instance_store_generation,
)
from perdura.infra.persistence.instance.store_layout import (
    DOMAIN_DB_NAME,
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
    instance_contexts_root,
    instance_upgrade_snapshot_root,
)
from perdura.infra.persistence.message_log.released_upgrade.namespace_owner import (
    give_generation_back_to_run,
)
from perdura.infra.persistence.message_log.schema import readonly_uri
from perdura.infra.persistence.message_log.store_publication import (
    reclaim_store_reservations,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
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

UPGRADE_SNAPSHOT_FORMAT_REVISION = 1
_MANIFEST_NAME = "manifest.json"
_STORES_DIRECTORY = "stores"
_STAGING_SUFFIX = ".partial"
_FILE_PERMISSIONS = 0o600


class UpgradeSnapshotManifest(BaseModel):
    """What one snapshot holds and the commit a failed switch returns to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    format_revision: int
    return_revision: str
    taken_at: float
    stores: tuple[Path, ...]

    @field_validator("format_revision")
    @classmethod
    def _known_revision(cls, value: int) -> int:
        if value != UPGRADE_SNAPSHOT_FORMAT_REVISION:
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


def _switch_holder() -> InstanceLockHolder:
    return InstanceLockHolder(
        pid=os.getpid(),
        started_at=time(),
        runtime_id=f"version-switch-{uuid4().hex}",
    )


def read_upgrade_snapshot(instance_root: Path) -> UpgradeSnapshotManifest | None:
    """Return the retained snapshot's manifest, or None when there is none."""

    manifest_path = instance_upgrade_snapshot_root(instance_root) / _MANIFEST_NAME
    try:
        payload = manifest_path.read_bytes()
    except FileNotFoundError:
        return None
    return UpgradeSnapshotManifest.model_validate_json(payload)


def upgrade_snapshot_store(instance_root: Path, store: Path) -> Path:
    """Where the snapshot keeps its copy of one Instance-relative store."""

    return instance_upgrade_snapshot_root(instance_root) / _STORES_DIRECTORY / store


def _copy_database(source: Path, target: Path) -> None:
    ensure_directory(target.parent)
    with (
        closing(sqlite3.connect(readonly_uri(source), uri=True)) as reader,
        closing(sqlite3.connect(target)) as writer,
    ):
        reader.backup(writer)
    target.chmod(_FILE_PERMISSIONS)
    sync_path(target)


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
    staging_root = snapshot_root.with_name(snapshot_root.name + _STAGING_SUFFIX)
    with InstanceLock(path=instance_lock_path(instance_root), holder=_switch_holder()):
        stores: list[Path] = []
        if instance_root.exists():
            reclaim_store_reservations(instance_root)
            inspection = await inspect_instance_store_generation(instance_root)
            candidates = (
                *(
                    (inspection.instance_log_path,)
                    if inspection.instance_log_exists
                    else ()
                ),
                *(root / DOMAIN_DB_NAME for root in inspection.context_roots),
            )
            stores.extend(path.relative_to(instance_root) for path in candidates)
        shutil.rmtree(staging_root, ignore_errors=True)
        ensure_directory(staging_root / _STORES_DIRECTORY)
        for store in stores:
            _copy_database(
                instance_root / store, staging_root / _STORES_DIRECTORY / store
            )
        manifest = UpgradeSnapshotManifest(
            format_revision=UPGRADE_SNAPSHOT_FORMAT_REVISION,
            return_revision=return_revision,
            taken_at=time(),
            stores=tuple(stores),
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
    repeating the restore completes it. A Context store the released build
    wrote gets back the namespace generation it names, if the upgraded Host
    dropped it once the store's CodeRun owned it.
    """

    manifest = read_upgrade_snapshot(instance_root)
    if manifest is None:
        raise FileNotFoundError(
            "restore_upgrade_snapshot: no retained snapshot; "
            f"instance_root={str(instance_root)!r}"
        )
    with InstanceLock(path=instance_lock_path(instance_root), holder=_switch_holder()):
        for store in manifest.stores:
            target = instance_root / store
            ensure_directory(target.parent)
            for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES:
                target.with_name(target.name + suffix).unlink(missing_ok=True)
            with (
                upgrade_snapshot_store(instance_root, store).open("rb") as source,
                staged_file(
                    target,
                    permissions=_FILE_PERMISSIONS,
                    mode=PublicationMode.REPLACE,
                ) as stream,
            ):
                shutil.copyfileobj(source, stream)
            if target.parent.parent == instance_contexts_root(instance_root):
                give_generation_back_to_run(target.parent)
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
    "discard_upgrade_snapshot",
    "read_upgrade_snapshot",
    "restore_upgrade_snapshot",
    "take_upgrade_snapshot",
    "upgrade_snapshot_store",
]
