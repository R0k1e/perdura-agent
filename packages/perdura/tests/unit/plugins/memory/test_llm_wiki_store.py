"""The memory store over one root.

Every assertion here is about what an agent or an operator can observe: the
bytes a write leaves on disk, what a read returns, which refusals name what,
and what one broken document costs the store around it.
"""

from __future__ import annotations

import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.plugin.memory_records import (
    MemoryRecord,
    MemorySearchFilters,
)
from perdura.plugins.builtin.llm_wiki.store import (
    INDEX_FILE_NAME,
    UnreadableMemoryDocument,
)


def _store_root(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    return root


def _seed(root: Path, relative: str, text: str) -> None:
    file_path = root / relative
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(text, encoding="utf-8")


@asynccontextmanager
async def _running_store(root: Path) -> AsyncIterator[AuthorizedMemoryStore]:
    """Start a store and always stop it, the way the Job's exit stack does."""

    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    await store.initialize()
    try:
        yield store
    finally:
        await store.shutdown()


@pytest.mark.asyncio
async def test_a_write_lands_at_the_path_the_agent_chose(tmp_path: Path) -> None:
    root = _store_root(tmp_path / "perdura-notes")

    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    path = await store.upsert(
        MemoryRecord(
            path="projects/perdura/okf-gaps.md",
            type="insight",
            title="Reader defects",
            content="Requiring six frontmatter keys rejects conformant stores.",
            description="Where the reader violates §11.",
            tags=("okf", "memory"),
        )
    )
    loaded = await store.get("projects/perdura/okf-gaps.md")

    assert path == "projects/perdura/okf-gaps.md"
    assert (root / "projects/perdura/okf-gaps.md").is_file()
    assert loaded.title == "Reader defects"
    assert loaded.path == "projects/perdura/okf-gaps.md"
    assert loaded.tags == ("okf", "memory")


@pytest.mark.asyncio
async def test_a_write_keeps_the_markdown_name_as_the_identity(
    tmp_path: Path,
) -> None:
    root = _store_root(tmp_path / "perdura-notes")
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )

    path = await store.upsert(
        MemoryRecord(
            path="projects/perdura/okf-gaps.md",
            type="insight",
            title="Reader defects",
            content="The suffix is the name.",
            description="Where the reader violates §11.",
        )
    )
    loaded = await store.get("projects/perdura/okf-gaps.md")

    assert path == "projects/perdura/okf-gaps.md"
    assert loaded.path == "projects/perdura/okf-gaps.md"
    assert (root / "projects/perdura/okf-gaps.md").is_file()
    assert not (root / "projects/perdura/okf-gaps.md.md").exists()


@pytest.mark.asyncio
async def test_a_reserved_filename_is_not_a_write_target(tmp_path: Path) -> None:
    root = _store_root(tmp_path / "memory")
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )

    for reserved_path in ("projects/index.md", "log.md"):
        with pytest.raises(ValueError):
            await store.upsert(
                MemoryRecord(
                    path=reserved_path,
                    type="insight",
                    title="Nope",
                    content="body",
                )
            )

    assert sorted(item.name for item in root.iterdir()) == []


@pytest.mark.asyncio
async def test_one_unparsable_document_denies_nothing(tmp_path: Path) -> None:
    """A document that cannot be parsed is a diagnostic, never a store failure."""

    root = _store_root(tmp_path / "vault")
    _seed(root, "alpha.md", "---\ntype: Reference\n---\n\nAlpha prose.\n")
    _seed(root, "beta.md", "Beta prose with no frontmatter at all.\n")
    _seed(root, "broken.md", "---\nkey: [unclosed\n---\n\nBroken.\n")

    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    indexed = [record.path for record in store.indexed_records()]
    diagnostics = store.diagnostics()
    alpha = await store.get("alpha.md")
    found = await store.search("prose")

    assert indexed == ["alpha.md", "beta.md"]
    assert alpha.type == "Reference"
    assert {hit.record.path for hit in found} == {"alpha.md", "beta.md"}
    assert [diagnostic.path for diagnostic in diagnostics] == ["broken.md"]
    assert diagnostics[0].reason


@pytest.mark.asyncio
async def test_a_search_filter_narrows_by_type_and_path_prefix(
    tmp_path: Path,
) -> None:
    root = _store_root(tmp_path / "vault")
    _seed(root, "notes/okf.md", "---\ntype: Reference\n---\n\nRuntime prose.\n")
    _seed(root, "work/okf.md", "---\ntype: insight\n---\n\nRuntime prose.\n")

    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    by_type = await store.search(
        "runtime", filters=MemorySearchFilters(type="Reference")
    )
    by_prefix = await store.search(
        "runtime", filters=MemorySearchFilters(path_prefix="work/")
    )

    assert [hit.record.path for hit in by_type] == ["notes/okf.md"]
    assert [hit.record.path for hit in by_prefix] == ["work/okf.md"]


@pytest.mark.asyncio
async def test_deleting_a_concept_removes_it_and_leaves_the_index(
    tmp_path: Path,
) -> None:
    root = _store_root(tmp_path / "memory")
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    await store.upsert(
        MemoryRecord(
            path="preferences.md",
            type="insight",
            title="Preferences",
            content="body",
        )
    )
    before = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")

    deleted = await store.delete("preferences.md")
    missing = await store.delete("preferences.md")

    assert deleted is True
    assert missing is False
    assert not (root / "preferences.md").exists()
    assert (root / INDEX_FILE_NAME).read_text(encoding="utf-8") == before
    assert "Preferences" in before


@pytest.mark.asyncio
async def test_no_log_is_written_and_one_authored_elsewhere_is_left_alone(
    tmp_path: Path,
) -> None:
    root = _store_root(tmp_path / "vault")
    log_text = "# Someone else's change log\n"
    _seed(root, "log.md", log_text)

    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    await store.upsert(
        MemoryRecord(
            path="scratch.md",
            type="insight",
            title="Scratch",
            content="body",
        )
    )

    assert (root / "log.md").read_text(encoding="utf-8") == log_text
    assert [record.path for record in store.indexed_records()] == ["scratch.md"]
    assert sorted(item.name for item in root.iterdir()) == [
        "index.md",
        "log.md",
        "scratch.md",
    ]


@pytest.mark.asyncio
async def test_a_direct_file_write_is_indexed_and_writes_no_row(
    tmp_path: Path,
) -> None:
    """The store is a directory; an outside create has no row until a write."""

    root = _store_root(tmp_path / "vault")

    async with _running_store(root) as store:
        _seed(root, "scratch.md", "---\ntype: insight\n---\n\nDropped in.\n")
        indexed = [record.path for record in store.indexed_records()]

    assert indexed == ["scratch.md"]
    assert not (root / INDEX_FILE_NAME).exists()


@pytest.mark.asyncio
async def test_admission_and_indexing_alone_modify_no_byte(tmp_path: Path) -> None:
    """A mounted vault is consumed, and consuming it is not a write."""

    root = _store_root(tmp_path / "vault")
    _seed(root, "projects/perdura.md", "Perdura is a runtime for Tasks.\n")
    _seed(root, "research/okf.md", "---\ntype: Reference\n---\n\nNotes.\n")
    before = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }

    async with _running_store(root) as store:
        found = await store.search("runtime")
        indexed = [record.path for record in store.indexed_records()]

    after = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }

    assert indexed == ["projects/perdura.md", "research/okf.md"]
    assert [hit.record.path for hit in found] == ["projects/perdura.md"]
    assert after == before


@pytest.mark.asyncio
async def test_a_runtime_holding_no_root_cannot_serve(tmp_path: Path) -> None:
    del tmp_path
    store = AuthorizedMemoryStore(implementations=builtin_implementations("llm-wiki"))

    assert store.is_available() is False
    with pytest.raises(ValueError):
        await store.initialize()


@pytest.mark.asyncio
async def test_a_read_that_changes_nothing_leaves_the_indexes_alone(
    tmp_path: Path,
) -> None:
    """Whether `index.md` exists is a fact about the store, not about reading it."""

    root = _store_root(tmp_path / "vault")
    _seed(root, "projects/perdura.md", "Perdura is a runtime for Tasks.\n")
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    concept_file = root / "projects" / "perdura.md"

    assert [record.path for record in store.indexed_records()] == [
        "projects/perdura.md"
    ]
    assert [record.path for record in store.indexed_records()] == [
        "projects/perdura.md"
    ]

    assert not (root / INDEX_FILE_NAME).exists()

    concept_file.write_text("Perdura runs Jobs.\n", encoding="utf-8")
    assert [record.path for record in store.indexed_records()] == [
        "projects/perdura.md"
    ]

    assert not (root / INDEX_FILE_NAME).exists()


@pytest.mark.asyncio
async def test_a_document_removed_outside_the_store_stops_being_read(
    tmp_path: Path,
) -> None:
    """A read answers for the store as it is now, not as it was when opened."""

    root = _store_root(tmp_path / "vault")
    _seed(root, "kept.md", "Kept.\n")
    _seed(root, "gone.md", "Gone.\n")

    async with _running_store(root) as store:
        assert [record.path for record in store.indexed_records()] == [
            "gone.md",
            "kept.md",
        ]
        (root / "gone.md").unlink()
        assert [record.path for record in store.indexed_records()] == ["kept.md"]
        assert [hit.record.path for hit in await store.search("Gone")] == []


def _preference(index: int) -> MemoryRecord:
    return MemoryRecord(
        path=f"preferences/p{index:02d}.md",
        type="insight",
        title=f"Preference {index:02d}",
        content=f"The user prefers option {index:02d} in every report.",
        description=f"Use when choosing option {index:02d} for the user",
    )


@pytest.mark.asyncio
async def test_replacing_a_document_keeps_its_existing_permissions(
    tmp_path: Path,
) -> None:
    root = _store_root(tmp_path / "memory")
    async with _running_store(root) as store:
        await store.upsert(_preference(1))
        document = root / "preferences" / "p01.md"
        assert stat.S_IMODE(document.stat().st_mode) == 0o644
        document.chmod(0o640)

        await store.upsert(
            _preference(1).model_copy(update={"content": "Updated body."})
        )

        assert stat.S_IMODE(document.stat().st_mode) == 0o640
        assert (await store.get("preferences/p01.md")).content == "Updated body."


@pytest.mark.asyncio
async def test_a_write_that_fails_before_its_rename_leaves_the_old_document_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store_root(tmp_path / "instance-memory")
    async with _running_store(root) as store:
        await store.upsert(_preference(1))
        before = (root / "preferences" / "p01.md").read_bytes()

        class PublicationInterrupted(OSError):
            pass

        def _interrupted(
            source: object, target: object, *, src_dir_fd: int, dst_dir_fd: int
        ) -> None:
            raise PublicationInterrupted

        monkeypatch.setattr(
            "perdura.infra.runtime.execution.memory_filesystem.os.replace", _interrupted
        )
        with pytest.raises(PublicationInterrupted):
            await store.upsert(
                _preference(1).model_copy(update={"content": "A different body."})
            )

    # The target still holds the whole earlier document, and no partial file
    # is left beside it for the store walk or a reader to meet.
    assert (root / "preferences" / "p01.md").read_bytes() == before
    assert sorted(path.name for path in (root / "preferences").iterdir()) == [
        INDEX_FILE_NAME,
        "p01.md",
    ]


@pytest.mark.asyncio
async def test_an_unreadable_index_is_named_and_denies_nothing(tmp_path: Path) -> None:
    root = tmp_path / "memory"
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    await store.upsert(
        MemoryRecord(path="kept.md", type="insight", title="Kept", content="body")
    )
    (root / "index.md").write_bytes(b"\xff\xfe not UTF-8")

    assert (await store.get("kept.md")).content == "body"
    assert [item.path for item in store.diagnostics()] == ["index.md"]
    with pytest.raises(UnreadableMemoryDocument, match="cannot be read"):
        await store.get("index.md")

    (root / "index.md").write_text("* [Kept](kept.md)\n", encoding="utf-8")
    assert store.diagnostics() == ()
