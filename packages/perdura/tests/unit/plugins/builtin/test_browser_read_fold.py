"""What the Host answers for a browser read whose result may exceed the read budget."""

from __future__ import annotations

import json

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.plugins.builtin.browser.browser_results import BROWSER_READ_CHAR_BUDGET
from perdura.plugins.builtin.browser.locator_members import LocatorMember
from perdura.plugins.builtin.browser.locator_replay import encode_result
from perdura.plugins.builtin.browser.locator_surface_generated import LOCATOR_MEMBERS


def _member(name: str) -> LocatorMember:
    (member,) = [member for member in LOCATOR_MEMBERS if member.name == name]
    return member


@given(characters=st.integers(min_value=0, max_value=BROWSER_READ_CHAR_BUDGET * 2))
def test_a_str_read_is_passed_through_unchanged(characters: int) -> None:
    text = "é" * characters

    answer = encode_result(_member("text_content"), text)

    assert answer == {"value": text}


@pytest.mark.parametrize("member_name", ["text_content", "aria_snapshot", "evaluate"])
def test_a_str_at_and_over_the_budget_is_unchanged(
    member_name: str,
) -> None:
    member = _member(member_name)
    at_budget = "a" * BROWSER_READ_CHAR_BUDGET
    over_budget = at_budget + "b"

    assert encode_result(member, at_budget) == {"value": at_budget}
    assert encode_result(member, over_budget) == {"value": over_budget}


def test_a_str_is_judged_by_its_characters_not_by_its_json_encoding() -> None:
    quoted = '"' * BROWSER_READ_CHAR_BUDGET

    assert len(json.dumps(quoted)) > BROWSER_READ_CHAR_BUDGET
    assert encode_result(_member("evaluate"), quoted) == {"value": quoted}


@pytest.mark.parametrize(
    "structured",
    [
        ["y" * BROWSER_READ_CHAR_BUDGET],
        {"key": "y" * BROWSER_READ_CHAR_BUDGET},
    ],
)
def test_a_structured_read_over_the_budget_answers_the_size_of_its_json_encoding(
    structured: list[str] | dict[str, str],
) -> None:
    answer = encode_result(_member("evaluate"), structured)

    assert answer == {"too_large": len(json.dumps(structured, ensure_ascii=False))}
    too_large = answer["too_large"]
    assert isinstance(too_large, int)
    assert too_large > BROWSER_READ_CHAR_BUDGET


def test_a_structured_read_within_the_budget_is_returned_as_it_is() -> None:
    structured = {"items": ["a", "b"], "count": 2, "missing": None}

    assert encode_result(_member("evaluate"), structured) == {"value": structured}
