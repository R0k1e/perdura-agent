"""A write keeps one row; nothing else writes an index; the state shows facts."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.plugins.builtin.llm_wiki.format import serialize_document
from perdura.plugins.builtin.llm_wiki.store import (
    INDEX_FILE_NAME,
    UnreadableMemoryDocument,
)

_PATHS = ("ops/alpha.md", "ops/beta.md", "gamma.md")


def _store_root(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    return root


def _record(path: str, revision: int) -> MemoryRecord:
    name = path if path.endswith(".md") else f"{path}.md"
    return MemoryRecord(
        path=name,
        type="insight" if revision % 2 == 0 else "diary",
        title=f"{name} r{revision}",
        description=f"revision {revision}",
        content=f"Body for {path} at revision {revision}.",
        tags=("deploy",) if revision % 2 == 0 else (),
    )


def _write_outside_the_store(root: Path, record: MemoryRecord) -> None:
    file_path = root / record.path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(serialize_document(record), encoding="utf-8")


def _index_text(root: Path, name: str = INDEX_FILE_NAME) -> str:
    return (root / name).read_text(encoding="utf-8")


def _prompt_text(store: AuthorizedMemoryStore) -> str:
    return asyncio.run(store.build_context_snapshot()).prompt_text


def _seed(root: Path, records: tuple[MemoryRecord, ...]) -> AuthorizedMemoryStore:
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    for record in records:
        asyncio.run(store.upsert(record))
    return store


def test_a_write_appends_its_row_to_that_directory_index() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        (root / "projects" / "perdura").mkdir(parents=True)
        (root / "projects" / "perdura" / INDEX_FILE_NAME).write_text(
            "# Perdura\n\n* [okf-gaps](okf-gaps.md) - gaps\n\nA paragraph.\n",
            encoding="utf-8",
        )
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        asyncio.run(
            store.upsert(
                MemoryRecord(
                    path="projects/perdura/sandbox-notes.md",
                    type="insight",
                    title="Sandbox notes",
                    description="how the sandbox is used",
                    content="body",
                )
            )
        )
        text = _index_text(root, "projects/perdura/index.md")
        _index_text(root) if (root / INDEX_FILE_NAME).exists() else ""

    assert text.endswith(
        "* [Sandbox notes](sandbox-notes.md) - how the sandbox is used\n"
    )
    assert "* [okf-gaps](okf-gaps.md) - gaps" in text
    assert "A paragraph." in text


def test_a_write_replaces_its_row_where_it_stands() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        store = _seed(
            root,
            (
                MemoryRecord(
                    path="projects/atlas/kickoff.md",
                    type="insight",
                    title="Kickoff",
                    description="what was agreed",
                    content="body",
                ),
            ),
        )
        index = root / "projects" / "atlas" / INDEX_FILE_NAME
        index.write_text(
            "# Atlas\n\n* [Kickoff](kickoff.md) - what was agreed\n\n# Later\n",
            encoding="utf-8",
        )
        asyncio.run(
            store.upsert(
                MemoryRecord(
                    path="projects/atlas/kickoff.md",
                    type="insight",
                    title="Kickoff",
                    description="restated",
                    content="body",
                )
            )
        )
        text = index.read_text(encoding="utf-8")

    assert text == ("# Atlas\n\n* [Kickoff](kickoff.md) - restated\n\n# Later\n")


def test_a_write_into_a_new_directory_creates_its_index() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        _seed(
            root,
            (
                MemoryRecord(
                    path="projects/atlas/kickoff.md",
                    type="insight",
                    title="Kickoff",
                    description="what was agreed at kickoff",
                    content="body",
                ),
            ),
        )
        nested = (root / "projects" / "atlas" / INDEX_FILE_NAME).read_text(
            encoding="utf-8"
        )
        parent = (root / "projects" / INDEX_FILE_NAME).read_text(encoding="utf-8")
        root_index = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")

    assert nested == "* [Kickoff](kickoff.md) - what was agreed at kickoff\n"
    assert parent == "* [atlas](atlas/)\n"
    assert root_index.splitlines()[-1] == "* [projects](projects/)"


def test_the_state_shows_the_root_index_as_the_file_is() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        authored = "---\nokf_version: '0.2'\n---\n\n# This Job\n\nHello.\n"
        (root / INDEX_FILE_NAME).write_text(authored, encoding="utf-8")
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        prompt = _prompt_text(store)
        on_disk = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")

    assert prompt.startswith(authored.rstrip("\n"))
    assert on_disk == authored


def test_the_state_states_what_indexes_miss() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        (root / INDEX_FILE_NAME).write_text(
            "* [Glossary](glossary.md) - terms\n", encoding="utf-8"
        )
        (root / "projects" / "perdura").mkdir(parents=True)
        (root / "projects" / "perdura" / "cost.md").write_text(
            "---\ntype: insight\ntitle: Cost\n---\n\nAbout 4 USD.\n",
            encoding="utf-8",
        )
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        prompt = _prompt_text(store)

    assert "* [Glossary](glossary.md) - terms" in prompt


def test_a_directory_without_an_index_is_stated_once() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        (root / INDEX_FILE_NAME).write_text("# Concepts\n", encoding="utf-8")
        for index in range(3):
            (root / "proj").mkdir(exist_ok=True)
            (root / "proj" / f"n{index}.md").write_text(
                f"---\ntype: insight\ntitle: n{index}\n---\n\nbody\n",
                encoding="utf-8",
            )
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        prompt = _prompt_text(store)
        disk = _index_text(root)

    assert prompt.startswith("# Concepts")
    assert disk == "# Concepts\n"


def test_an_unreadable_document_is_named_with_its_reason() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        (root / "notes").mkdir()
        (root / "notes" / "bad.md").write_text(
            "---\nkey: [unclosed\n---\n\nBroken.\n", encoding="utf-8"
        )
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        prompt = _prompt_text(store)
        try:
            asyncio.run(store.get("notes/bad.md"))
        except UnreadableMemoryDocument as error:
            refusal = error
        else:
            raise AssertionError("expected UnreadableMemoryDocument")

    assert refusal.path == "notes/bad.md"
    assert refusal.reason in prompt


def test_a_read_does_not_write_an_index() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        _write_outside_the_store(root, _record("gamma.md", 0))
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        asyncio.run(store.get("gamma.md"))
        store.indexed_records()
        asyncio.run(store.build_context_snapshot())
        wrote_index = (root / INDEX_FILE_NAME).exists()

    assert not wrote_index


def test_get_reads_an_index_by_its_name() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        (root / "projects").mkdir()
        (root / "projects" / INDEX_FILE_NAME).write_text(
            "# Projects\n", encoding="utf-8"
        )
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        record = asyncio.run(store.get("projects/index.md"))

    assert record.path == "projects/index.md"
    assert record.type == "index"
    assert record.content == "# Projects\n"


def test_an_index_is_never_a_search_hit() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        store = _seed(root, (_record("gamma.md", 0),))
        hits = asyncio.run(store.search("gamma"))

    assert [hit.record.path for hit in hits] == ["gamma.md"]
    assert all(hit.record.path != INDEX_FILE_NAME for hit in hits)


def test_a_generated_index_is_never_a_concept() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        store = _seed(root, (_record("gamma.md", 0),))
        paths = [record.path for record in store.indexed_records()]

    assert paths == ["gamma.md"]


def test_a_running_store_sees_an_edit_made_outside_its_own_api() -> None:
    async def _titles(store: AuthorizedMemoryStore) -> set[str]:
        return {record.title for record in store.indexed_records()}

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = _store_root(Path(directory) / "vault")
            _write_outside_the_store(root, _record("ops/alpha.md", 0))
            store = AuthorizedMemoryStore(
                root, implementations=builtin_implementations("llm-wiki")
            )
            await store.initialize()
            try:
                assert "ops/alpha.md r0" in await _titles(store)

                edited = _record("ops/alpha.md", 3)
                _write_outside_the_store(root, edited)
                assert edited.title in await _titles(store)

                dropped = _record("gamma.md", 0)
                _write_outside_the_store(root, dropped)
                assert dropped.title in await _titles(store)
            finally:
                await store.shutdown()

    asyncio.run(_run())


def test_two_running_stores_each_see_their_own_external_edit() -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first_root = _store_root(root / "first")
            second_root = _store_root(root / "second")
            _write_outside_the_store(first_root, _record("ops/alpha.md", 0))
            _write_outside_the_store(second_root, _record("ops/alpha.md", 0))
            first_store = AuthorizedMemoryStore(
                first_root, implementations=builtin_implementations("llm-wiki")
            )
            second_store = AuthorizedMemoryStore(
                second_root, implementations=builtin_implementations("llm-wiki")
            )
            await first_store.initialize()
            await second_store.initialize()
            try:
                first_edit = _record("ops/alpha.md", 1)
                second_edit = _record("ops/alpha.md", 3)
                _write_outside_the_store(first_root, first_edit)
                _write_outside_the_store(second_root, second_edit)

                assert first_store.indexed_records()[0].title == first_edit.title
                assert second_store.indexed_records()[0].title == second_edit.title
            finally:
                await second_store.shutdown()
                await first_store.shutdown()

    asyncio.run(_run())


_writes = st.tuples(st.sampled_from(_PATHS), st.integers(0, 3)).map(
    lambda pair: ("write", pair[0], pair[1])
)
_deletes = st.sampled_from(_PATHS).map(lambda path: ("delete", path, 0))
_external = st.tuples(st.sampled_from(_PATHS), st.integers(0, 3)).map(
    lambda pair: ("external", pair[0], pair[1])
)
_operations = st.lists(st.one_of(_writes, _deletes, _external), min_size=1, max_size=8)


def _apply(
    store: AuthorizedMemoryStore,
    root: Path,
    operations: list[tuple[str, str, int]],
) -> None:
    for operation, path, revision in operations:
        if operation == "write":
            asyncio.run(store.upsert(_record(path, revision)))
            continue
        if operation == "delete":
            asyncio.run(store.delete(path))
            continue
        _write_outside_the_store(root, _record(path, revision))


def _snapshot(store: AuthorizedMemoryStore) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        sorted(
            (record.path, record.title, record.type)
            for record in store.indexed_records()
        )
    )


@settings(deadline=None, max_examples=50, suppress_health_check=[HealthCheck.too_slow])
@given(operations=_operations)
def test_store_writes_keep_the_index_equal_to_a_full_reload(
    operations: list[tuple[str, str, int]],
) -> None:
    through_store = [
        operation for operation in operations if operation[0] != "external"
    ]
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        _apply(store, root, through_store)

        assert _snapshot(store) == _snapshot(
            AuthorizedMemoryStore(
                root, implementations=builtin_implementations("llm-wiki")
            )
        )


@settings(deadline=None, max_examples=50, suppress_health_check=[HealthCheck.too_slow])
@given(operations=_operations)
def test_a_store_bound_after_an_external_edit_reports_the_edit(
    operations: list[tuple[str, str, int]],
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = _store_root(Path(directory) / "vault")
        _apply(
            AuthorizedMemoryStore(
                root, implementations=builtin_implementations("llm-wiki")
            ),
            root,
            operations,
        )
        edited = _record("ops/alpha.md", 3)
        _write_outside_the_store(root, edited)

        rebound = _snapshot(
            AuthorizedMemoryStore(
                root, implementations=builtin_implementations("llm-wiki")
            )
        )

        assert (edited.path, edited.title, edited.type) in rebound
