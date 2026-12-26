"""What the drive holds when the power fails, while the Host still runs.

A killed process loses nothing it committed, so killing a Host shows nothing
about a power loss. This keeps each store as it was when SQLite last made the
drive hold it, and brings the Instance back to exactly that. The worst order is
assumed: a commit that was not synced is lost, a file removed after it is gone.
The cache of the Instance is no store and stays as it is.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import aiosqlite
import pytest
from perdura.infra.persistence.instance.store_layout import (
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
    instance_cache_root,
)

_WAL = "-wal"
_SYNCS_EACH_COMMIT = 2


def _database_of(path: Path) -> Path:
    for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES:
        if path.name.endswith(suffix):
            return path.with_name(path.name.removesuffix(suffix))
    return path


class Drive:
    """The drive under one Instance root, from a moment at which it rests."""

    def __init__(self, root: Path, kept: Path) -> None:
        self._root = root.resolve()
        self._kept = kept
        self._power = True
        self._removed: tuple[Path, ...] = ()

    def attach(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Take what lies there now as held, and follow every later commit."""

        cache = instance_cache_root(self._root)

        def no_store(folder: str, names: list[str]) -> set[str]:
            return {
                name
                for name in names
                if (path := Path(folder) / name) == cache or path.is_socket()
            }

        shutil.copytree(self._root, self._kept, symlinks=True, ignore=no_store)
        commit = aiosqlite.Connection.commit

        async def commit_and_keep(connection: aiosqlite.Connection) -> None:
            await commit(connection)
            settings = [
                next(iter(await connection.execute_fetchall(f"PRAGMA {name}")))[0]
                for name in ("synchronous", "fullfsync")
            ]
            if settings == [_SYNCS_EACH_COMMIT, 1]:
                ((_, _, database),) = await connection.execute_fetchall(
                    "PRAGMA database_list"
                )
                self._hold(Path(database))

        monkeypatch.setattr(aiosqlite.Connection, "commit", commit_and_keep)

    def _hold(self, database: Path) -> None:
        database = database.resolve()
        if not self._power or not database.is_relative_to(self._root):
            return
        for held in (database, database.with_name(f"{database.name}{_WAL}")):
            shutil.copyfile(held, self._place(held))
        # A value has its own file, synced before the row that names it commits.
        for value in (database.parent / "resources").rglob("*"):
            if value.is_file() and not self._place(value).exists():
                shutil.copyfile(value, self._place(value))

    def _place(self, path: Path) -> Path:
        place = self._kept / path.relative_to(self._root)
        place.parent.mkdir(parents=True, exist_ok=True)
        return place

    def fail(self) -> None:
        """From now on nothing reaches the drive any more."""

        if not self._power:
            return
        self._power = False
        self._removed = tuple(
            kept
            for kept in self._kept.rglob("*")
            if not kept.is_symlink()
            and not (self._root / _database_of(kept).relative_to(self._kept)).exists()
        )

    def restore(self) -> None:
        """Put back what the drive held. The Host has stopped."""

        assert not self._power
        for path in self._removed:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        # Moved, not removed: the sandbox leaves folders there that only it may read.
        lost = self._root.rename(self._kept.with_name(f"{self._kept.name}-lost"))
        self._kept.rename(self._root)
        cache = instance_cache_root(self._root)
        if (left := lost / cache.relative_to(self._root)).exists():
            left.rename(cache)


__all__ = ["Drive"]
