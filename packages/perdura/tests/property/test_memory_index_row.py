"""A write keeps one list-item row whose first link is the document's name."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.plugins.builtin.llm_wiki.format import (
    directory_of,
    first_list_item_destination,
    index_name_for,
    resolve_store_link,
)

_PATHS = ("alpha.md", "notes/beta.md", "notes/deep/gamma.md", "delta.md")
_LINE_BREAKS_YAML_REREADS = "\x7f\x85" + chr(0x2028) + chr(0x2029)
_HOSTILE_ALPHABET = st.one_of(
    st.characters(
        blacklist_categories=("Cs", "Cc"),
        blacklist_characters=_LINE_BREAKS_YAML_REREADS,
    ),
    st.sampled_from(list('\n\t []()`<>"\\*#-!|_~=:&')),
)
_HOSTILE_TEXT = st.one_of(
    st.text(alphabet=_HOSTILE_ALPHABET, max_size=400),
    st.sampled_from(
        [
            "* [Forged](forged.md) - a second row",
            "line one\n* [Forged](forged.md)\nline three",
            "![image](x.png) `code` <https://example.test> [a](b)",
            "---\ntitle: fake\n---\nbody",
            "```python\n* [Forged](forged.md)\n```",
            "]( [ ) \\] \\\\ ]",
            "中文 文本 " * 60,
            "x" * 900,
        ]
    ),
)
_TAGS = st.lists(_HOSTILE_TEXT.filter(lambda text: text.strip() != ""), max_size=3)


def _record(path: str, title: str, description: str, body: str, tags: list[str]):
    return MemoryRecord(
        path=path,
        type="insight",
        title=title or path,
        description=description,
        content=body,
        tags=tuple(tags),
    )


def _indexes(records: list[MemoryRecord]) -> dict[str, str]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "vault"
        root.mkdir()
        store = AuthorizedMemoryStore(
            root, implementations=builtin_implementations("llm-wiki")
        )
        for record in records:
            asyncio.run(store.upsert(record))
        texts = {
            index_name_for(record.path): (root / index_name_for(record.path)).read_text(
                encoding="utf-8"
            )
            for record in records
        }
    return texts


concepts = st.lists(
    st.tuples(_HOSTILE_TEXT, _HOSTILE_TEXT, _HOSTILE_TEXT, _TAGS),
    min_size=1,
    max_size=len(_PATHS),
)


@settings(deadline=None, max_examples=60, suppress_health_check=[HealthCheck.too_slow])
@given(drawn=concepts)
def test_every_write_keeps_one_row_in_its_directory_index(
    drawn: list[tuple[str, str, str, list[str]]],
) -> None:
    records = [
        _record(path, title, description, body, tags)
        for path, (title, description, body, tags) in zip(_PATHS, drawn, strict=False)
    ]

    texts = _indexes(records)
    for record in records:
        index_name = index_name_for(record.path)
        directory = directory_of(record.path)
        rows = [
            line
            for line in texts[index_name].splitlines()
            if first_list_item_destination(line) is not None
        ]
        matching = [
            line
            for line in rows
            if resolve_store_link(
                first_list_item_destination(line) or "", from_directory=directory
            )
            == record.path
        ]
        assert len(matching) == 1, (record.path, rows)


@settings(deadline=None, max_examples=60, suppress_health_check=[HealthCheck.too_slow])
@given(drawn=concepts)
def test_a_write_does_not_add_a_row_to_another_directory_index(
    drawn: list[tuple[str, str, str, list[str]]],
) -> None:
    records = [
        _record(path, title, description, body, tags)
        for path, (title, description, body, tags) in zip(_PATHS, drawn, strict=False)
    ]

    texts = _indexes(records)
    for record in records:
        own = index_name_for(record.path)
        for index_name, text in texts.items():
            if index_name == own:
                continue
            directory = directory_of(index_name)
            for line in text.splitlines():
                destination = first_list_item_destination(line)
                if destination is None:
                    continue
                try:
                    resolved = resolve_store_link(destination, from_directory=directory)
                except ValueError:
                    continue
                assert resolved != record.path
