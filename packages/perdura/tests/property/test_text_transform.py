"""Property tests for the shared outbound text pipeline.

States invariants rather than enumerating cases: chunking never exceeds the cap
and is lossless; markdown splitting never severs a fenced block; reflow leaves
fenced/structured lines untouched.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.plugins.gateway.common.text_transform import (
    chunk_text,
    is_structured_line,
    reflow_markdown,
    split_markdown,
    wrap_plain_line,
)


@given(text=st.text(), max_chars=st.integers(min_value=1, max_value=64))
def test_chunk_text_never_exceeds_cap(text: str, max_chars: int) -> None:
    chunks = chunk_text(text, max_chars)
    assert all(len(chunk) <= max_chars for chunk in chunks)


@given(text=st.text(), max_chars=st.integers(min_value=1, max_value=64))
def test_chunk_text_is_lossless(text: str, max_chars: int) -> None:
    assert "".join(chunk_text(text, max_chars)) == text


def test_chunk_text_empty_returns_empty_list() -> None:
    assert chunk_text("", 10) == []


@given(max_chars=st.integers(max_value=0))
def test_chunk_text_rejects_nonpositive_cap(max_chars: int) -> None:
    with pytest.raises(ValueError, match="max_chars must be positive"):
        chunk_text("x", max_chars)


@given(
    lines=st.lists(
        st.text(alphabet=st.characters(blacklist_characters="\n`")), max_size=20
    ),
    max_chars=st.integers(min_value=8, max_value=200),
)
def test_split_markdown_non_fenced_respects_cap(
    lines: list[str], max_chars: int
) -> None:
    # Lines short enough to fit; no fences. Every chunk must stay within the cap.
    bounded_lines = [line[: max_chars - 1] for line in lines]
    content = "\n".join(bounded_lines)
    for chunk in split_markdown(content, max_chars):
        assert len(chunk) <= max_chars


def test_split_markdown_keeps_code_fence_whole() -> None:
    fenced = "```\n" + "\n".join(f"line{i}" for i in range(40)) + "\n```"
    content = f"intro\n{fenced}\noutro"
    chunks = split_markdown(content, 40)
    # The fenced block, though larger than the cap, must live in a single chunk
    # with balanced fences (even count of ``` markers).
    fenced_chunks = [chunk for chunk in chunks if "```" in chunk]
    assert len(fenced_chunks) == 1
    assert fenced_chunks[0].count("```") == 2


@given(
    text=st.text(alphabet=st.characters(blacklist_characters="`"), max_size=400),
    line_width=st.integers(min_value=8, max_value=80),
)
def test_reflow_markdown_wraps_plain_prose(text: str, line_width: int) -> None:
    reflowed = reflow_markdown(text, line_width)
    for line in reflowed.splitlines():
        if is_structured_line(line):
            continue
        # Plain prose lines wrap to <= line_width unless a single token exceeds it.
        if " " in line.strip():
            tokens = line.split()
            longest = max((len(token) for token in tokens), default=0)
            assert len(line) <= line_width or longest > line_width


def test_reflow_markdown_leaves_fenced_block_untouched() -> None:
    content = (
        "```\nthis is a very long code line that should not be wrapped at all\n```"
    )
    assert reflow_markdown(content, 10) == content


@given(line_width=st.integers(max_value=0))
def test_wrap_plain_line_rejects_nonpositive_width(line_width: int) -> None:
    with pytest.raises(ValueError, match="line_width must be positive"):
        wrap_plain_line("x", line_width)
