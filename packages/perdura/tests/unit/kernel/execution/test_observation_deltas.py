from __future__ import annotations

from dataclasses import dataclass

from hypothesis import given
from hypothesis import strategies as st
from perdura.kernel.execution.observation_deltas import (
    NamespaceDiffKind,
    namespace_category_diff,
    text_size,
    text_size_delta,
)


def test_text_size_keeps_characters_and_utf8_bytes_distinct() -> None:
    measured = text_size("内容")

    assert measured.characters == 2
    assert measured.utf8_bytes == 6


def test_text_size_delta_reports_growth_against_previous() -> None:
    delta = text_size_delta("内容更多", "内容")

    assert delta.current.characters == 4
    assert delta.character_delta == 2
    assert delta.utf8_byte_delta == 6


def test_text_size_delta_against_empty_previous_is_the_current_size() -> None:
    delta = text_size_delta("abc", "")

    assert delta.character_delta == 3
    assert delta.utf8_byte_delta == 3


@dataclass(frozen=True)
class _Item:
    public_path: str
    type_label: str
    excerpt: str
    fingerprint: str | None = None


def _diff(current: tuple[_Item, ...], previous: tuple[_Item, ...]):
    return namespace_category_diff(
        current,
        previous,
        key=lambda item: item.public_path,
        type_label=lambda item: item.type_label,
        excerpt=lambda item: item.excerpt,
        fingerprint=lambda item: item.fingerprint,
    )


def test_diff_reports_added_item_with_no_previous_excerpt() -> None:
    rows = _diff(
        current=(_Item("count", "int", "15"),),
        previous=(),
    )

    assert len(rows) == 1
    assert rows[0].kind is NamespaceDiffKind.ADDED
    assert rows[0].public_path == "count"
    assert rows[0].current_excerpt == "15"
    assert rows[0].previous_excerpt is None


def test_diff_reports_removed_item_with_no_current_excerpt() -> None:
    rows = _diff(
        current=(),
        previous=(_Item("scratch", "str", "'tmp'"),),
    )

    assert len(rows) == 1
    assert rows[0].kind is NamespaceDiffKind.REMOVED
    assert rows[0].public_path == "scratch"
    assert rows[0].current_excerpt is None
    assert rows[0].previous_excerpt == "'tmp'"


def test_diff_reports_changed_item_with_both_excerpts() -> None:
    rows = _diff(
        current=(_Item("raw_path", "str", "'cal/dark_002.fits'"),),
        previous=(_Item("raw_path", "str", "'cal/dark_001.fits'"),),
    )

    assert len(rows) == 1
    assert rows[0].kind is NamespaceDiffKind.CHANGED
    assert rows[0].current_excerpt == "'cal/dark_002.fits'"
    assert rows[0].previous_excerpt == "'cal/dark_001.fits'"


def test_diff_reports_changed_item_when_only_type_label_differs() -> None:
    rows = _diff(
        current=(_Item("x", "int", "1"),),
        previous=(_Item("x", "str", "1"),),
    )

    assert len(rows) == 1
    assert rows[0].kind is NamespaceDiffKind.CHANGED


def test_diff_omits_unchanged_item() -> None:
    rows = _diff(
        current=(_Item("header_map", "dict", "{...}"),),
        previous=(_Item("header_map", "dict", "{...}"),),
    )

    assert rows == ()


def test_diff_reports_a_different_fingerprint_behind_an_equal_excerpt() -> None:
    rows = _diff(
        current=(_Item("analysis", "dict", "{'a': ...", "after"),),
        previous=(_Item("analysis", "dict", "{'a': ...", "before"),),
    )

    assert len(rows) == 1
    assert rows[0].kind is NamespaceDiffKind.CHANGED
    assert rows[0].current_excerpt == rows[0].previous_excerpt == "{'a': ..."


def test_diff_omits_an_equal_fingerprint_behind_a_different_excerpt() -> None:
    rows = _diff(
        current=(_Item("record", "Record", "<at 0x2>", "same"),),
        previous=(_Item("record", "Record", "<at 0x1>", "same"),),
    )

    assert rows == ()


def test_diff_compares_excerpts_when_a_side_recorded_no_fingerprint() -> None:
    rows = _diff(
        current=(_Item("x", "int", "2", "digest"),),
        previous=(_Item("x", "int", "1", None),),
    )

    assert [row.kind for row in rows] == [NamespaceDiffKind.CHANGED]


def test_diff_against_empty_previous_marks_every_current_item_added() -> None:
    rows = _diff(
        current=(_Item("x", "int", "1"), _Item("y", "str", "'a'")),
        previous=(),
    )

    assert len(rows) == 2
    assert all(row.kind is NamespaceDiffKind.ADDED for row in rows)


def test_diff_result_order_is_deterministic_by_key() -> None:
    rows = _diff(
        current=(_Item("zeta", "int", "1"), _Item("alpha", "int", "2")),
        previous=(),
    )

    assert [row.public_path for row in rows] == ["alpha", "zeta"]


_item_strategy = st.builds(
    _Item,
    public_path=st.sampled_from(["a", "b", "c", "d"]),
    type_label=st.sampled_from(["int", "str", "dict"]),
    excerpt=st.text(max_size=8),
)


def _unique_by_path(items: list[_Item]) -> tuple[_Item, ...]:
    seen: dict[str, _Item] = {}
    for item in items:
        seen[item.public_path] = item
    return tuple(seen.values())


@given(st.lists(_item_strategy, max_size=6))
def test_diffing_a_collection_against_itself_yields_no_rows(
    raw_items: list[_Item],
) -> None:
    items = _unique_by_path(raw_items)

    assert _diff(items, items) == ()


@given(st.lists(_item_strategy, max_size=6), st.lists(_item_strategy, max_size=6))
def test_every_delta_row_key_belongs_to_current_or_previous(
    raw_current: list[_Item], raw_previous: list[_Item]
) -> None:
    current = _unique_by_path(raw_current)
    previous = _unique_by_path(raw_previous)
    current_keys = {item.public_path for item in current}
    previous_keys = {item.public_path for item in previous}

    rows = _diff(current, previous)

    for row in rows:
        assert row.public_path in current_keys | previous_keys


@given(st.lists(_item_strategy, max_size=6), st.lists(_item_strategy, max_size=6))
def test_diff_never_reports_a_key_more_than_once(
    raw_current: list[_Item], raw_previous: list[_Item]
) -> None:
    current = _unique_by_path(raw_current)
    previous = _unique_by_path(raw_previous)

    rows = _diff(current, previous)

    reported = [row.public_path for row in rows]
    assert len(reported) == len(set(reported))
