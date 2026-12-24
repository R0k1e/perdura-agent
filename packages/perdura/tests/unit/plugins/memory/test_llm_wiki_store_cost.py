"""What one memory operation costs, counted rather than timed.

A read of a store whose directories have not changed lists no directory and
parses no document; a write renders the rows it changed; a snapshot of a store
that has not changed is not rendered again. Each is checked at two store sizes,
so the count it asserts is one that does not grow with the store. Every
external edit must still reach the next read.

Directories are dated into the past before a read is counted: a directory
modified moments before a walk cannot be trusted to show a later change in its
mtime (the file system's clock may not have ticked), so the store walks it
again until it is old enough. That is the only reason a fresh directory is
walked twice.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers import authorized_memory_store as memory_peer
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.plugins.builtin.llm_wiki import store as wiki_store
from perdura.plugins.builtin.llm_wiki.format import serialize_document
from perdura.plugins.builtin.llm_wiki.store import INDEX_FILE_NAME

_AN_HOUR_AGO = 3600


@dataclass
class _Work:
    listings: int = 0
    document_reads: int = 0
    index_writes: int = 0
    rows_rendered: int = 0


def _concept(path: str) -> MemoryRecord:
    name = path if path.endswith(".md") else f"{path}.md"
    return MemoryRecord(
        path=name,
        type="insight",
        title=f"Concept {name}",
        description=f"Use when {name} matters",
        content=f"The body of {name}.",
        tags=("area/sub", "plain"),
    )


def _populate(root: Path, concepts: int) -> None:
    for index in range(concepts):
        record = _concept(f"area-{index % 5}/concept-{index}.md")
        file_path = root / record.path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(serialize_document(record), encoding="utf-8")


def _date_every_directory_into_the_past(root: Path) -> None:
    for directory, _subdirectories, _files in os.walk(root):
        status = os.stat(directory)
        os.utime(
            directory,
            ns=(
                status.st_atime_ns,
                status.st_mtime_ns - _AN_HOUR_AGO * 1_000_000_000,
            ),
        )


@contextmanager
def _counted(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Work]:
    work = _Work()
    real_scandir = os.scandir
    real_listdir = os.listdir
    real_rglob = Path.rglob
    real_read_observation = memory_peer.observe_memory_read
    real_replace = os.replace
    real_index_row = wiki_store.index_row

    def scandir(path: str | Path = ".") -> Iterator[os.DirEntry[str]]:
        work.listings += 1
        return real_scandir(path)

    def listdir(path: str | Path | int = ".") -> list[str]:
        work.listings += 1
        return real_listdir(path)

    def rglob(self: Path, pattern: str) -> Iterator[Path]:
        work.listings += 1
        return real_rglob(self, pattern)

    def read_text(path: Path) -> None:
        if path.suffix == ".md" and path.name != INDEX_FILE_NAME:
            work.document_reads += 1
        real_read_observation(path)

    # The store replaces a document by renaming a finished file over it, so a
    # write of index.md is one rename onto that name.
    def replace(
        source: str | Path,
        target: str | Path,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        if Path(target).name == INDEX_FILE_NAME:
            work.index_writes += 1
        real_replace(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    def counted_index_row(*, title: str, target: str, description: str) -> str:
        work.rows_rendered += 1
        return real_index_row(title=title, target=target, description=description)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scandir)
        patch.setattr(os, "listdir", listdir)
        patch.setattr(Path, "rglob", rglob)
        patch.setattr(memory_peer, "observe_memory_read", read_text)
        patch.setattr(os, "replace", replace)
        patch.setattr(wiki_store, "index_row", counted_index_row)
        yield work


async def _loaded_store(root: Path, concepts: int) -> AuthorizedMemoryStore:
    root.mkdir(parents=True, exist_ok=True)
    _populate(root, concepts)
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    await store.initialize()
    await store.build_context_snapshot()
    _date_every_directory_into_the_past(root)
    # The first read after the directories were dated is the one that learns
    # they can now be trusted.
    await store.get("area-0/concept-0.md")
    return store


@pytest.mark.asyncio
async def test_an_unchanged_store_is_not_walked_by_a_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OSW-AN-UNCHANGED-MEMORY-STORE-IS-NOT-WALKED."""

    for concepts in (10, 200):
        store = await _loaded_store(tmp_path / f"store-{concepts}", concepts)
        with _counted(monkeypatch) as work:
            await store.get("area-1/concept-1.md")
            await store.search("body")
            await store.build_context_snapshot()
            store.indexed_records()

        # Four reads list the root and the five areas once each.
        assert work.listings == 4 * 6, (concepts, work)
        assert work.document_reads == 0, (concepts, work)
        assert work.index_writes == 0, (concepts, work)
        await store.shutdown()


@pytest.mark.asyncio
async def test_every_external_edit_reaches_the_next_read(tmp_path: Path) -> None:
    """OSW-AN-UNCHANGED-MEMORY-STORE-IS-NOT-WALKED: skipping the walk never
    hides a change, whichever directory it lands in."""

    root = tmp_path / "store"
    store = await _loaded_store(root, 10)
    (root / "empty" / "deeper").mkdir(parents=True)
    _date_every_directory_into_the_past(root)
    await store.get("area-0/concept-0.md")

    added = _concept("area-2/added.md")
    (root / "area-2" / "added.md").write_text(
        serialize_document(added), encoding="utf-8"
    )
    nested = _concept("empty/deeper/nested.md")
    (root / "empty" / "deeper" / "nested.md").write_text(
        serialize_document(nested), encoding="utf-8"
    )
    edited = _concept("area-3/concept-3.md").model_copy(update={"title": "Edited"})
    (root / "area-3" / "concept-3.md").write_text(
        serialize_document(edited), encoding="utf-8"
    )
    (root / "area-4" / "concept-4.md").unlink()

    paths = {record.path for record in store.indexed_records()}
    assert {"area-2/added.md", "empty/deeper/nested.md"} <= paths
    assert (await store.get("area-3/concept-3.md")).title == "Edited"
    await store.shutdown()


@pytest.mark.asyncio
async def test_a_write_renders_what_it_changed_and_index_md_stays_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OSW-A-MEMORY-WRITE-RENDERS-WHAT-IT-CHANGED."""

    for concepts in (10, 200):
        root = tmp_path / f"store-{concepts}"
        store = await _loaded_store(root, concepts)
        with _counted(monkeypatch) as upsert_work:
            await store.upsert(_concept("fresh/one.md"))
        nested_index = (root / "fresh" / INDEX_FILE_NAME).read_text(encoding="utf-8")
        parent_index = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")
        with _counted(monkeypatch) as delete_work:
            await store.delete("area-0/concept-0.md")
        first = await store.build_context_snapshot()
        _date_every_directory_into_the_past(root)
        await store.get("fresh/one.md")
        with _counted(monkeypatch) as snapshot_work:
            second = await store.build_context_snapshot()

        assert upsert_work.rows_rendered == 2, (concepts, upsert_work)
        assert upsert_work.index_writes == 2, (concepts, upsert_work)
        assert "* [Concept fresh/one.md](one.md)" in nested_index
        assert parent_index.splitlines()[-1] == "* [fresh](fresh/)"
        assert delete_work.rows_rendered == 0, (concepts, delete_work)
        assert delete_work.index_writes == 0, (concepts, delete_work)
        assert snapshot_work.rows_rendered == 0, (concepts, snapshot_work)
        assert second == first
        await store.shutdown()


@pytest.mark.asyncio
async def test_rewriting_an_unchanged_concept_leaves_index_md_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OSW-A-MEMORY-WRITE-RENDERS-WHAT-IT-CHANGED: index.md is written only
    when its text changes."""

    root = tmp_path / "store"
    store = await _loaded_store(root, 10)
    await store.upsert(_concept("fresh/one.md"))
    with _counted(monkeypatch) as work:
        await store.upsert(_concept("fresh/one.md"))

    assert work.rows_rendered == 1, work
    assert work.index_writes == 1, work
    await store.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ("add", "replace_file", "replace_directory"))
async def test_external_changes_with_restored_mtime_reach_a_warm_store(
    tmp_path: Path, change: str
) -> None:
    root = tmp_path / "store"
    store = await _loaded_store(root, 10)
    directory = root / "area-1"
    before = directory.stat()
    original = directory / "concept-1.md"
    original_status = original.stat()
    changed = _concept("area-1/changed.md").model_copy(
        update={"title": "Changed", "content": "Fresh external evidence"}
    )
    if change == "add":
        (directory / "changed.md").write_text(serialize_document(changed))
    elif change == "replace_file":
        changed = changed.model_copy(update={"path": "area-1/concept-1.md"})
        replacement = tmp_path / "replacement.md"
        replacement.write_text(serialize_document(changed))
        os.utime(
            replacement, ns=(original_status.st_atime_ns, original_status.st_mtime_ns)
        )
        os.replace(replacement, original)
    else:
        directory.rename(tmp_path / "retained")
        directory.mkdir()
        (directory / "changed.md").write_text(serialize_document(changed))
    os.utime(directory, ns=(before.st_atime_ns, before.st_mtime_ns))
    try:
        paths = {record.path for record in store.indexed_records()}
        assert changed.path in paths
        assert (await store.get(changed.path)).content == changed.content
        if change == "replace_directory":
            assert "area-1/concept-1.md" not in paths
    finally:
        await store.shutdown()
