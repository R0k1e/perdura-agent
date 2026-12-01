"""Every browser member that reads the page states what its row says.

GIST-DECLARED, GIST-FAMILIES: the browser surface is generated from
Playwright, so a new read would arrive with no row form. The plugin classifies
reads by name and refuses one it has not classified.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.tool.definition import ToolCallOutcome
from perdura.abi.tool.gist import HEAD_CHARS
from perdura.abi.tool.specification import ToolGist
from perdura.plugins.builtin.browser.browser_gists import (
    member_gist,
    member_outcome,
)
from perdura.plugins.builtin.browser.locator_members import (
    LocatorMember,
    LocatorMemberKind,
)
from perdura.plugins.builtin.browser.locator_surface_generated import (
    LOCATOR_MEMBERS,
    PAGE_MEMBERS,
    SESSION_MEMBERS,
)
from perdura.primitive.text import CELL_MARK

_EXPOSED = tuple(
    member
    for member in (*LOCATOR_MEMBERS, *PAGE_MEMBERS, *SESSION_MEMBERS)
    if member.exposed
)


def _member(name: str) -> LocatorMember:
    return next(member for member in _EXPOSED if member.name == name)


def test_every_exposed_member_has_a_row_form() -> None:
    forms = {member.name: member_gist(member) for member in _EXPOSED}

    assert set(forms.values()) == set(ToolGist)
    digested_kinds = {
        member.kind for member in _EXPOSED if forms[member.name] is ToolGist.DIGEST
    }
    assert digested_kinds <= {LocatorMemberKind.READ, LocatorMemberKind.SCRIPT}


def test_a_read_nobody_classified_is_refused() -> None:
    unclassified = _member("inner_text").model_copy(update={"name": "outer_text"})

    with pytest.raises(ValueError, match="outer_text"):
        member_gist(unclassified)


_SHOWN_READS = (
    "aria_snapshot",
    "inner_text",
    "text_content",
    "all_inner_texts",
    "all_text_contents",
)


@pytest.mark.parametrize("name", _SHOWN_READS)
def test_a_read_made_to_see_the_page_answers_with_what_it_read(name: str) -> None:
    """READ-SHOWS-001: the row of a text or snapshot read is the text itself."""

    text = "".join(f"- listitem: entry {number}\n" for number in range(200))
    value: object = [text, text] if name.startswith("all_") else text

    for member in (m for m in _EXPOSED if m.name == name):
        assert member_gist(member) is ToolGist.VALUE
        assert member_outcome(member, value) is value


@given(lines=st.lists(st.text(alphabet="ab é", max_size=60), max_size=80))
def test_a_markup_read_states_its_real_size_and_head(lines: list[str]) -> None:
    text = "\n".join(lines)

    outcome = member_outcome(_member("inner_html"), text)

    assert isinstance(outcome, ToolCallOutcome)
    assert outcome.return_value is text
    gist = outcome.gist
    if gist is text:
        return
    assert isinstance(gist, dict)
    assert gist["chars"] == len(text)
    assert gist["lines"] == len(text.splitlines())
    head = str(gist["head"])
    if len(text) <= HEAD_CHARS:
        assert head == text
    else:
        assert head.endswith(CELL_MARK)
        assert text.startswith(head[: -len(CELL_MARK)])


@given(
    entries=st.lists(
        st.fixed_dictionaries(
            {"type": st.sampled_from(("log", "error")), "text": st.text(max_size=300)}
        ),
        max_size=12,
    )
)
def test_a_recorded_list_states_its_count_and_its_last_entries(
    entries: list[dict[str, str]],
) -> None:
    outcome = member_outcome(_member("console_messages"), entries)

    assert isinstance(outcome, ToolCallOutcome)
    assert outcome.return_value is entries
    gist = outcome.gist
    if gist is entries:
        return
    assert isinstance(gist, dict)
    assert gist["items"] == len(entries)
    last = gist["last"]
    assert isinstance(last, list) and 0 < len(last) <= 3
    for shown, real in zip(last, entries[-len(last) :], strict=True):
        assert shown["type"] == real["type"]
        shown_text = shown["text"]
        assert isinstance(shown_text, str)
        assert len(shown_text) <= 120
        # cut() marks a string past the preview budget, so the mark is not
        # part of the original text.
        if len(real["text"]) <= 120:
            assert shown_text == real["text"]
        else:
            assert shown_text.endswith(CELL_MARK)
            assert real["text"].startswith(shown_text[: -len(CELL_MARK)])


def test_a_scalar_read_and_an_action_answer_with_their_value() -> None:
    assert member_outcome(_member("count"), 7) == 7
    assert member_outcome(_member("click"), None) is None
