"""What a write keeps in an index, observed through the public store surfaces."""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.plugins.builtin.llm_wiki.format import index_row
from perdura.plugins.builtin.llm_wiki.store import (
    INDEX_DIRECTORY_ROW_LIMIT,
    INDEX_FILE_NAME,
    MemoryIndexDirectoryRowLimit,
)


@contextmanager
def _vault() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "vault"
        root.mkdir()
        yield root


def _concept(path: str, **fields: object) -> MemoryRecord:
    name = path
    values: dict[str, object] = {
        "path": name,
        "type": "insight",
        "title": Path(name).stem.replace("-", " ").title(),
        "content": f"Body of {name}.",
        **fields,
    }
    return MemoryRecord.model_validate(values)


def _seed(root: Path, *records: MemoryRecord) -> AuthorizedMemoryStore:
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    for record in records:
        asyncio.run(store.upsert(record))
    return store


def _section(store: AuthorizedMemoryStore) -> str:
    return asyncio.run(store.build_context_snapshot()).prompt_text


def test_a_root_write_keeps_a_relative_row_with_title_and_description() -> None:
    with _vault() as root:
        _seed(
            root,
            _concept(
                "deploy.md",
                title="Deploy window",
                description="Use when scheduling a release.",
            ),
        )
        row = (root / INDEX_FILE_NAME).read_text(encoding="utf-8").splitlines()[-1]

    assert row == ("* [Deploy window](deploy.md) - Use when scheduling a release.")


def test_a_nested_write_keeps_its_row_in_that_directory() -> None:
    with _vault() as root:
        store = _seed(
            root,
            _concept(
                "ops/deploy.md",
                title="Deploy window",
                description="Use when scheduling a release.",
            ),
        )
        own = (root / "ops" / INDEX_FILE_NAME).read_text(encoding="utf-8")
        parent = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")
        prompt = _section(store)
        mutated = store.mutated_index_names()

    assert own == ("* [Deploy window](deploy.md) - Use when scheduling a release.\n")
    assert parent.splitlines()[-1] == "* [ops](ops/)"
    assert parent.startswith("---\nokf_version: '0.2'\n---\n")
    assert prompt == parent.rstrip("\n")
    assert mutated == ("ops/index.md", INDEX_FILE_NAME)


def test_a_three_level_write_fills_each_ancestor_index() -> None:
    with _vault() as root:
        store = _seed(
            root,
            _concept("a/b/c/doc.md", title="Doc", description="A fact."),
        )
        own = (root / "a" / "b" / "c" / INDEX_FILE_NAME).read_text(encoding="utf-8")
        near = (root / "a" / "b" / INDEX_FILE_NAME).read_text(encoding="utf-8")
        mid = (root / "a" / INDEX_FILE_NAME).read_text(encoding="utf-8")
        root_index = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")
        prompt = _section(store)

    assert own == "* [Doc](doc.md) - A fact.\n"
    assert near == "* [c](c/)\n"
    assert mid == "* [b](b/)\n"
    assert root_index == ("---\nokf_version: '0.2'\n---\n\n* [a](a/)\n")
    assert prompt == root_index.rstrip("\n")
    assert store.mutated_index_names() == (
        "a/b/c/index.md",
        "a/b/index.md",
        "a/index.md",
        INDEX_FILE_NAME,
    )


def test_an_existing_agent_directory_pointer_line_is_left_untouched() -> None:
    authored = "* [ops](ops/) - Agent authored ops.\n"
    with _vault() as root:
        (root / INDEX_FILE_NAME).write_text(authored, encoding="utf-8")
        store = _seed(
            root,
            _concept(
                "ops/other.md",
                title="Other",
                description="A second ops note.",
            ),
        )
        parent = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")
        own = (root / "ops" / INDEX_FILE_NAME).read_text(encoding="utf-8")

    assert parent == authored
    assert own == "* [Other](other.md) - A second ops note.\n"
    assert store.mutated_index_names() == ("ops/index.md",)


def test_a_file_route_create_still_reports_a_missing_pointer() -> None:
    with _vault() as root:
        store = _seed(
            root,
            _concept("ops/deploy.md", title="Deploy", description="When."),
        )
        after_write = _section(store)
        parent = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")
        (root / "ops" / "dropped.md").write_text(
            "---\ntype: insight\ntitle: Dropped\n---\n\nNo row.\n",
            encoding="utf-8",
        )
        after_file = _section(store)

    assert after_write == parent.rstrip("\n")
    assert "ops/dropped.md is not in ops/index.md" in after_file


def test_a_host_directory_pointer_has_no_description() -> None:
    with _vault() as root:
        _seed(root, _concept("ops/deploy.md", title="Deploy", description="When."))
        parent = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")

    pointer = index_row(title="ops", target="ops/", description="")
    assert parent.splitlines()[-1] == pointer


def test_a_directory_index_md_destination_is_left_untouched() -> None:
    authored = "* [ops](ops/index.md) - keep me.\n"
    with _vault() as root:
        (root / INDEX_FILE_NAME).write_text(authored, encoding="utf-8")
        store = _seed(
            root,
            _concept("ops/deploy.md", title="Deploy", description="When."),
        )
        parent = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")

    assert parent == authored
    assert store.mutated_index_names() == ("ops/index.md",)


def test_a_write_past_the_row_limit_leaves_no_document() -> None:
    rows = "\n".join(
        f"* [Doc {index}](doc-{index:02d}.md)"
        for index in range(INDEX_DIRECTORY_ROW_LIMIT)
    )
    with _vault() as root:
        (root / "ops").mkdir()
        (root / "ops" / INDEX_FILE_NAME).write_text(f"{rows}\n", encoding="utf-8")
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        try:
            asyncio.run(
                store.upsert(
                    _concept("ops/extra.md", title="Extra", description="One more.")
                )
            )
        except MemoryIndexDirectoryRowLimit as error:
            raised = error
        else:
            raise AssertionError("expected MemoryIndexDirectoryRowLimit")
        document_absent = not (root / "ops" / "extra.md").exists()
        own_index = (root / "ops" / INDEX_FILE_NAME).read_text(encoding="utf-8")
        root_absent = not (root / INDEX_FILE_NAME).exists()

    assert raised.directory == "ops"
    assert raised.count == INDEX_DIRECTORY_ROW_LIMIT
    assert raised.limit == INDEX_DIRECTORY_ROW_LIMIT
    assert document_absent
    assert own_index == f"{rows}\n"
    assert root_absent


def test_an_ancestor_past_the_row_limit_leaves_no_document() -> None:
    rows = "\n".join(
        f"* [Doc {index}](doc-{index:02d}.md)"
        for index in range(INDEX_DIRECTORY_ROW_LIMIT)
    )
    with _vault() as root:
        (root / INDEX_FILE_NAME).write_text(f"{rows}\n", encoding="utf-8")
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        try:
            asyncio.run(
                store.upsert(
                    _concept("ops/extra.md", title="Extra", description="One more.")
                )
            )
        except MemoryIndexDirectoryRowLimit as error:
            raised = error
        else:
            raise AssertionError("expected MemoryIndexDirectoryRowLimit")
        document_absent = not (root / "ops" / "extra.md").exists()
        nested_index_absent = not (root / "ops" / INDEX_FILE_NAME).exists()
        root_index = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")

    assert raised.directory == ""
    assert raised.count == INDEX_DIRECTORY_ROW_LIMIT
    assert raised.limit == INDEX_DIRECTORY_ROW_LIMIT
    assert document_absent
    assert nested_index_absent
    assert root_index == f"{rows}\n"


def test_replacing_an_existing_row_at_the_limit_succeeds() -> None:
    rows = "\n".join(
        ["* [Kept](kept.md) - first."]
        + [
            f"* [Doc {index}](doc-{index:02d}.md)"
            for index in range(INDEX_DIRECTORY_ROW_LIMIT - 1)
        ]
    )
    with _vault() as root:
        (root / INDEX_FILE_NAME).write_text(f"{rows}\n", encoding="utf-8")
        (root / "kept.md").write_text(
            "---\ntype: insight\ntitle: Kept\ndescription: first.\n---\n\nBody.\n",
            encoding="utf-8",
        )
        store = _seed(
            root,
            _concept("kept.md", title="Kept", description="restated."),
        )
        text = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")
        kept = (root / "kept.md").is_file()
        mutated = store.mutated_index_names()

    assert "* [Kept](kept.md) - restated." in text
    assert kept
    assert mutated == (INDEX_FILE_NAME,)


def test_a_search_does_not_write_an_index() -> None:
    with _vault() as root:
        (root / "plain.md").write_text(
            "---\ntype: insight\ntitle: Plain\n---\n\nJust the facts.\n",
            encoding="utf-8",
        )
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        asyncio.run(store.search("facts"))
        wrote_index = (root / INDEX_FILE_NAME).exists()

    assert not wrote_index


def test_delete_does_not_rewrite_an_index() -> None:
    with _vault() as root:
        store = _seed(root, _concept("plain.md", title="Plain", description="facts"))
        before = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")
        asyncio.run(store.delete("plain.md"))
        after = (root / INDEX_FILE_NAME).read_text(encoding="utf-8")
        _section(store)

    assert after == before
