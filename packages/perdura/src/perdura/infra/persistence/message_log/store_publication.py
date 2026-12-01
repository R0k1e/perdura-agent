"""Own temporary SQLite families, atomic publication and abandoned reservations."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from perdura.infra.persistence.context.layout import is_context_store_directory
from perdura.infra.persistence.instance.store_layout import (
    DOMAIN_DB_NAME,
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
    instance_message_log_path,
)
from perdura.kernel.messaging.message_log import MessageLogOperationFailed
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    publish_staged,
    sync_path,
)

type StoreIdentity = tuple[int, int]


class MessageLogStoreAlreadyExists(RuntimeError):
    """Exclusive MessageLog creation found an existing filesystem entry."""

    def __init__(self, *, path: Path) -> None:
        self.path = path
        super().__init__(
            "SQLiteMessageLog.create_exclusive: store path already exists; "
            f"path={str(path)!r}"
        )


_RESERVATION = re.compile(
    rf"\.{re.escape(DOMAIN_DB_NAME)}\."
    r"(?:[a-z0-9_]{8}\.provisioning|genupgrade-[a-z0-9_]{8}\.tmp)"
    rf"(?:{'|'.join(re.escape(suffix) for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES)})?"
)


def reserve_store_exclusively(path: Path) -> tuple[Path, StoreIdentity]:
    ensure_directory(path.parent)
    descriptor, raw_path = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".provisioning", dir=path.parent
    )
    try:
        metadata = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    return Path(raw_path), (metadata.st_dev, metadata.st_ino)


def publish_owned_reservation(
    temporary: Path,
    target: Path,
    identity: StoreIdentity,
    *,
    replace: bool = False,
) -> None:
    require_owned_reservation(temporary, identity)
    if replace:
        _checkpoint_replaced_store(target)
    sync_path(temporary)
    try:
        publish_staged(
            temporary,
            target,
            mode=PublicationMode.REPLACE if replace else PublicationMode.EXCLUSIVE,
        )
    except FileExistsError as error:
        raise MessageLogStoreAlreadyExists(path=target) from error
    _remove_sidecars(temporary)


def _checkpoint_replaced_store(target: Path) -> None:
    """Keep the old incarnation complete before retiring its WAL family."""

    with closing(sqlite3.connect(f"{target.as_uri()}?mode=rw", uri=True)) as connection:
        result = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if result is None or result[0] != 0:
            raise MessageLogOperationFailed(
                location="publish_owned_reservation",
                path=target,
                reason=f"Canonical WAL could not be checkpointed before replacement: {result!r}",
            )


def require_owned_reservation(path: Path, identity: StoreIdentity) -> None:
    try:
        metadata = path.stat(follow_symlinks=False)
    except FileNotFoundError as error:
        raise MessageLogStoreAlreadyExists(path=path) from error
    if (metadata.st_dev, metadata.st_ino) != identity:
        raise MessageLogStoreAlreadyExists(path=path)


def remove_owned_reservation(path: Path, identity: StoreIdentity) -> None:
    try:
        metadata = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return
    if (metadata.st_dev, metadata.st_ino) == identity:
        path.unlink()
        _remove_sidecars(path)


def _remove_sidecars(path: Path) -> None:
    for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES:
        path.with_name(f"{path.name}{suffix}").unlink(missing_ok=True)


def reclaim_store_reservations(instance_root: Path) -> None:
    """Reclaim exact unpublished families while the caller holds the Instance lock."""

    if any(path.is_symlink() for path in (instance_root, *instance_root.parents)):
        return
    directories = [instance_message_log_path(instance_root).parent]
    contexts = instance_root / "contexts"
    if contexts.is_dir() and not contexts.is_symlink():
        directories.extend(
            child
            for child in contexts.iterdir()
            if not child.is_symlink()
            and child.is_dir()
            and is_context_store_directory(instance_root, child)
        )
    for directory in directories:
        if not directory.is_dir() or any(
            path.is_symlink() for path in (directory, *directory.parents)
        ):
            continue
        for child in directory.iterdir():
            if _RESERVATION.fullmatch(child.name) and stat.S_ISREG(
                child.stat(follow_symlinks=False).st_mode
            ):
                child.unlink()
