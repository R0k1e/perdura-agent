"""The digest helper states sizes and previews that are true of its input.

GIST-VOCABULARY: every digest is built by ``perdura.abi.tool.gist``. Whatever
it is given, the sizes it reports are the input's real sizes, a preview is a
real piece of the input and never longer than its bound, and a small result is
returned unchanged.
"""

from __future__ import annotations

import json

from hypothesis import example, given
from hypothesis import strategies as st
from perdura.abi.tool.definition import ToolCallOutcome
from perdura.abi.tool.gist import (
    HEAD_CHARS,
    PREVIEW_ITEMS,
    PREVIEW_KEYS,
    SMALL_CHARS,
    TAIL_CHARS,
    TAIL_LINES,
    cut_strings,
    digest_outcome,
    first_items,
    gist_of,
    last_items,
    shape_digest,
    stays_itself,
    tail_digest,
    text_digest,
)
from perdura.abi.tool.gist import (
    head as gist_head,
)
from perdura.primitive.text import CELL_MARK, clip_cell

_TEXT = st.text(alphabet=st.sampled_from("ab \n\té"), max_size=900)
_JSON = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-(10**6), max_value=10**6),
        st.text(alphabet="abc", max_size=40),
    ),
    lambda children: st.one_of(
        st.lists(children, max_size=30),
        st.dictionaries(st.text(alphabet="klm", max_size=3), children, max_size=30),
    ),
    max_leaves=40,
)


@given(text=_TEXT)
@example(text="")
@example(text="x" * 5000)
@example(text="\n".join(str(n) for n in range(400)))
def test_a_text_digest_reports_the_real_sizes_and_a_real_head(text: str) -> None:
    digest = text_digest(text)

    assert digest["chars"] == len(text)
    assert digest["lines"] == len(text.splitlines())
    head = digest["head"]
    assert isinstance(head, str)
    assert len(head) == min(len(text), HEAD_CHARS)
    if len(text) <= HEAD_CHARS:
        assert head == text
    else:
        assert head.endswith(CELL_MARK)
        assert text.startswith(head[: -len(CELL_MARK)])


@given(text=_TEXT)
@example(text="")
@example(text="y" * 5000)
@example(text="\n".join(str(n) for n in range(400)) + "\n")
def test_a_tail_digest_reports_the_real_sizes_and_a_real_tail(text: str) -> None:
    digest = tail_digest(text)

    assert digest["chars"] == len(text)
    assert digest["lines"] == len(text.splitlines())
    assert ("tail" in digest) == bool(text)
    if text:
        tail = digest["tail"]
        assert isinstance(tail, str)
        assert len(tail) <= TAIL_CHARS
        assert len(tail.splitlines()) <= TAIL_LINES
        joined = "\n".join(text.splitlines())
        if tail.startswith(CELL_MARK):
            assert joined.endswith(tail[len(CELL_MARK) :])
        else:
            assert joined.endswith(tail)


@given(items=st.lists(st.integers(), max_size=40), count=st.integers(0, 12))
def test_a_list_preview_is_a_real_end_of_the_list_within_its_bound(
    items: list[int], count: int
) -> None:
    first = first_items(items, count)
    last = last_items(items, count)
    bound = min(count, PREVIEW_ITEMS)

    assert first == items[: len(first)]
    assert len(first) == min(len(items), bound)
    assert len(last) == min(len(items), bound)
    assert items[len(items) - len(last) :] == last


@given(value=_JSON)
@example(value={"k": "v" * 400})
@example(value=["w" * 50] * 20)
def test_a_shape_digest_is_consistent_with_its_value(value: object) -> None:
    digest = shape_digest(value)

    if isinstance(value, str):
        assert digest == {
            "type": "str",
            "chars": len(value),
            "head": gist_head(value),
        }
        return
    encoded = json.dumps(value, ensure_ascii=False)
    assert digest["type"] == type(value).__name__
    assert digest["chars"] == len(encoded)
    head = digest["head"]
    assert isinstance(head, str)
    assert len(head) <= HEAD_CHARS
    if head.endswith(CELL_MARK):
        assert encoded.startswith(head[: -len(CELL_MARK)])
    else:
        assert encoded.startswith(head)
    if isinstance(value, dict):
        keys = digest["keys"]
        assert keys == list(value)[:PREVIEW_KEYS]
        assert ("items" in digest) == (len(value) > PREVIEW_KEYS)
    if isinstance(value, list):
        assert digest["items"] == len(value)


@given(value=_JSON)
@example(value=0)
@example(value=None)
@example(value=True)
@example(value="s" * SMALL_CHARS)
def test_a_small_result_is_its_own_gist_and_a_large_one_is_its_digest(
    value: object,
) -> None:
    marker = {"digested": True}
    gist = gist_of(value, lambda _value: marker)
    small = (
        value is None
        or isinstance(value, bool | int | float)
        or (len(json.dumps(value, ensure_ascii=False)) <= SMALL_CHARS)
    )

    assert stays_itself(value) == small
    assert gist is (value if small else marker)

    outcome = digest_outcome(value, lambda _value: marker)
    assert isinstance(outcome, ToolCallOutcome)
    assert outcome.return_value is value
    assert outcome.receipt_payload is value
    assert outcome.gist is gist


@given(
    item=st.one_of(
        _TEXT,
        st.dictionaries(st.sampled_from(("a", "b")), st.one_of(_TEXT, st.integers())),
    ),
    limit=st.integers(1, 150),
)
def test_a_cut_preview_element_keeps_its_keys_and_bounds_its_strings(
    item: object, limit: int
) -> None:
    preview = cut_strings(item, limit)

    if isinstance(item, str):
        assert preview == clip_cell(item, limit)
        return
    assert isinstance(item, dict) and isinstance(preview, dict)
    assert list(preview) == list(item)
    for key, value in item.items():
        if isinstance(value, str):
            assert preview[key] == clip_cell(value, limit)
        else:
            assert preview[key] == value
