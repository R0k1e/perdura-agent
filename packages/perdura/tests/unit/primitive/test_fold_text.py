"""The one fold, read back through the one reader."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.kernel.execution import observation_render
from perdura.kernel.execution.agent_prompt_mailbox_fold import render_gist
from perdura.kernel.execution.observation_render import VARIABLES_TABLE_COLUMN_LIMIT
from perdura.primitive import text as primitive_text
from perdura.primitive.text import (
    NOT_RECOVERABLE,
    OBSERVATION_TEXT_CHAR_LIMIT,
    Keep,
    RecoveryKind,
    clip_cell,
    clip_list,
    fold_text,
    next_call,
    omission_comment,
    page_text,
    read_omission,
    whole_at,
)


def test_text_at_the_limit_is_unchanged() -> None:
    folded = fold_text("hello", limit=5, keep=Keep.BOTH, where=NOT_RECOVERABLE)

    assert folded.text == "hello"
    assert folded.total_characters == 5
    assert folded.omitted_characters == 0
    assert read_omission(folded.text) is None


def test_a_both_ends_fold_keeps_the_stated_ends() -> None:
    folded = fold_text("abcdefghij", limit=5, keep=Keep.BOTH, where=NOT_RECOVERABLE)

    assert folded.total_characters == 10
    assert folded.omitted_characters == 5
    assert folded.text.startswith("ab")
    assert folded.text.endswith("hij")
    omission = read_omission(folded.text.splitlines()[2])
    assert omission is not None
    assert omission.count == 5
    assert omission.things == "characters"
    assert omission.recovery is RecoveryKind.NONE


def test_a_start_fold_keeps_the_prefix() -> None:
    folded = fold_text(
        "abcdefghij",
        limit=4,
        keep=Keep.START,
        where=whole_at("show(path='/w/a')"),
    )

    assert folded.text.startswith("abcd")
    assert folded.omitted_characters == 6
    omission = read_omission(folded.text.splitlines()[-1])
    assert omission is not None
    assert omission.recovery is RecoveryKind.PLACE
    assert omission.target == "show(path='/w/a')"


def test_an_end_fold_keeps_the_suffix() -> None:
    folded = fold_text(
        "abcdefghij",
        limit=4,
        keep=Keep.END,
        where=whole_at("history()"),
    )

    assert folded.text.endswith("ghij")
    assert folded.omitted_characters == 6
    omission = read_omission(folded.text.splitlines()[0])
    assert omission is not None
    assert omission.recovery is RecoveryKind.PLACE
    assert omission.target == "history()"


def test_observation_bound_does_not_cut_ten_thousand_characters() -> None:
    text = "a" * 4_000 + "middle" + "z" * 5_994

    folded = fold_text(
        text,
        limit=OBSERVATION_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=NOT_RECOVERABLE,
    )

    assert folded.text == text
    assert folded.omitted_characters == 0


def test_an_omission_comment_parses_as_a_continuation() -> None:
    line = omission_comment(
        12,
        "characters",
        next_call("await show(path='/w/a.txt', offset=12, limit=12)"),
    )

    omission = read_omission(line)
    assert omission is not None
    assert omission.count == 12
    assert omission.things == "characters"
    assert omission.recovery is RecoveryKind.NEXT
    assert omission.target == "await show(path='/w/a.txt', offset=12, limit=12)"


@given(
    text=st.text(min_size=1),
    limit=st.integers(min_value=1, max_value=100),
    keep=st.sampled_from(tuple(Keep)),
)
def test_fold_text_retains_the_stated_ends(text: str, limit: int, keep: Keep) -> None:
    folded = fold_text(text, limit=limit, keep=keep, where=NOT_RECOVERABLE)

    assert folded.total_characters == len(text)
    if len(text) <= limit:
        assert folded.text == text
        assert folded.omitted_characters == 0
        return
    assert folded.omitted_characters == len(text) - limit
    marks = [
        read_omission(line)
        for line in folded.text.splitlines()
        if read_omission(line) is not None
        and read_omission(line).count == folded.omitted_characters
        and read_omission(line).recovery is RecoveryKind.NONE
    ]
    assert marks
    if keep is Keep.START:
        assert folded.text.startswith(text[:limit])
    elif keep is Keep.END:
        assert folded.text.endswith(text[-limit:])
    else:
        head = limit // 2
        tail = limit - head
        assert folded.text.startswith(text[:head])
        assert folded.text.endswith(text[-tail:])


def test_a_view_mark_count_tracks_the_mailbox_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = "a" * (primitive_text.MAILBOX_ITEM_TEXT_CHAR_LIMIT + 40)
    before = fold_text(
        payload,
        limit=primitive_text.MAILBOX_ITEM_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=NOT_RECOVERABLE,
    )
    monkeypatch.setattr(
        primitive_text,
        "MAILBOX_ITEM_TEXT_CHAR_LIMIT",
        primitive_text.MAILBOX_ITEM_TEXT_CHAR_LIMIT + 7,
    )
    after = fold_text(
        payload,
        limit=primitive_text.MAILBOX_ITEM_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=NOT_RECOVERABLE,
    )
    before_mark = next(
        mark
        for line in before.text.splitlines()
        if (mark := read_omission(line)) is not None
    )
    after_mark = next(
        mark
        for line in after.text.splitlines()
        if (mark := read_omission(line)) is not None
    )

    assert after_mark.count == before_mark.count - 7
    rendering = render_gist(payload, coordinate="me.mailbox[0][0]")
    assert str(after_mark.count) in "\n".join(rendering.guide)


def test_a_short_list_mark_count_tracks_the_column_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [f"c{index}" for index in range(20)]
    kept = VARIABLES_TABLE_COLUMN_LIMIT
    before = clip_list(items, kept)
    monkeypatch.setattr(
        observation_render,
        "VARIABLES_TABLE_COLUMN_LIMIT",
        kept + 7,
    )
    after = clip_list(items, observation_render.VARIABLES_TABLE_COLUMN_LIMIT)

    assert f"({20 - kept} more)" in before
    assert f"({20 - (kept + 7)} more)" in after


def test_a_page_tracks_the_show_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = "x" * (primitive_text.SHOW_TEXT_WINDOW_CHARS + 50)
    before = page_text(payload)
    monkeypatch.setattr(
        primitive_text,
        "SHOW_TEXT_WINDOW_CHARS",
        primitive_text.SHOW_TEXT_WINDOW_CHARS + 7,
    )
    after = page_text(payload)

    assert before.truncated
    assert after.truncated
    assert isinstance(before.next_offset, int)
    assert isinstance(after.next_offset, int)
    assert after.limit == before.limit + 7
    assert before.next_offset is not None
    assert after.next_offset is not None
    assert after.next_offset == before.next_offset + 7


@given(text=st.text(), limit=st.integers(min_value=1, max_value=80))
def test_clip_cell_fits_the_limit(text: str, limit: int) -> None:
    clipped = clip_cell(text, limit)

    assert len(clipped) <= limit
    if len(text) <= limit:
        assert clipped == text
        return
    assert clipped.endswith("…")
    assert text.startswith(clipped[:-1])


@pytest.mark.parametrize(
    "offset,limit,expected,end",
    [
        (0, 8, "one\ntwo\n", 8),
        (0, 6, "one\n", 4),
        (4, 6, "two\n", 8),
        (8, 5, "third", 13),
    ],
)
def test_a_show_page_continues_after_the_last_complete_line(
    offset: int, limit: int, expected: str, end: int
) -> None:
    source = "one\ntwo\nthird line"
    page = page_text(source, offset=offset, limit=limit)
    assert page.text == expected
    assert page.next_offset == end
    assert page.text == source[offset:end]
    assert page.offset == offset
    assert page.limit == limit
    following = page_text(source, offset=end)
    assert page.text + following.text == source[offset:]
