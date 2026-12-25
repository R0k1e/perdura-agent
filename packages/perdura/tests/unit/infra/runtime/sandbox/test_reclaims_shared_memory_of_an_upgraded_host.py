"""An upgraded Host releases the shared memory a killed 0.1.4 Host left."""

from __future__ import annotations

import secrets
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path

import pytest
from loguru import logger
from perdura.infra.runtime.sandbox.blob_store import reclaim_shared_blob_journals

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_ALLOCATIONS = ("0a1b2c", "3d4e5f")


class _Store:
    """The journal and segments release 0.1.4 made for one sandbox."""

    def __init__(self, root: Path, release: ExitStack) -> None:
        self.root = root / "shared-blob-owners"
        # A segment name is global to the machine and these tests run in
        # parallel, so each store takes a namespace of the 22 characters 0.1.4 used.
        self.namespace = secrets.token_hex(11)
        self.journal = self.root / self.namespace
        self.journal.mkdir(parents=True)
        self._release = release
        self._folder = Path("/dev/shm") / self.namespace
        if sys.platform == "linux":
            self._folder.mkdir(mode=0o700)
            release.callback(self._remove_folder)

    def _remove_folder(self) -> None:
        if self._folder.exists():
            for left in self._folder.iterdir():
                left.unlink()
            self._folder.rmdir()

    def leave(self, allocation: str) -> None:
        """Mark an allocation, then make its segment, as 0.1.4 did."""

        (self.journal / allocation).touch()
        name = f"{self.namespace}_{allocation}"
        if sys.platform == "linux":
            (self._folder / name).write_bytes(b"left")
            return
        segment = SharedMemory(name=name, create=True, size=4, track=False)
        segment.close()
        self._release.callback(self._unlink, name)

    @staticmethod
    def _unlink(name: str) -> None:
        try:
            left = SharedMemory(name=name, track=False)
        except FileNotFoundError:
            return
        left.close()
        left.unlink()

    def holds(self, allocation: str) -> bool:
        name = f"{self.namespace}_{allocation}"
        if sys.platform == "linux":
            return (self._folder / name).exists()
        try:
            SharedMemory(name=name, track=False).close()
        except FileNotFoundError:
            return False
        return True


@pytest.fixture
def store(tmp_path: Path) -> Iterator[_Store]:
    with ExitStack() as release:
        yield _Store(tmp_path, release)


def test_every_segment_the_journal_names_is_released(store: _Store) -> None:
    for allocation in _ALLOCATIONS:
        store.leave(allocation)
    # Killed between the mark and its segment.
    (store.journal / "ffffff").touch()
    assert all(store.holds(allocation) for allocation in _ALLOCATIONS)

    reclaim_shared_blob_journals(store.root)

    assert not any(store.holds(allocation) for allocation in _ALLOCATIONS)
    assert not store.root.exists()
    reclaim_shared_blob_journals(store.root)


def test_what_cannot_be_released_is_logged_and_tried_again(store: _Store) -> None:
    for allocation in _ALLOCATIONS:
        store.leave(allocation)
    store.journal.chmod(0o500)
    warnings: list[str] = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        reclaim_shared_blob_journals(store.root)
    finally:
        logger.remove(sink)
        store.journal.chmod(0o700)

    assert any(str(store.journal) in line for line in warnings)
    assert sorted(item.name for item in store.journal.iterdir()) == sorted(_ALLOCATIONS)

    reclaim_shared_blob_journals(store.root)
    assert not store.root.exists()


def test_a_folder_that_is_no_journal_is_left_alone(tmp_path: Path) -> None:
    kept = tmp_path / "shared-blob-owners" / "other"
    kept.mkdir(parents=True)

    reclaim_shared_blob_journals(kept.parent)

    assert kept.exists()
