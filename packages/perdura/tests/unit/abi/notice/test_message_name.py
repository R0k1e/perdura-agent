from __future__ import annotations

from string import ascii_lowercase

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message_name import MessageName, parse_message_name

_LOWERCASE_LETTER = st.sampled_from(tuple(ascii_lowercase))
_MESSAGE_SEGMENT = st.one_of(
    _LOWERCASE_LETTER,
    st.tuples(
        _LOWERCASE_LETTER,
        st.text(alphabet=f"{ascii_lowercase}_", max_size=30),
        _LOWERCASE_LETTER,
    ).map("".join),
)
_STRUCTURED_NAME = st.lists(
    _MESSAGE_SEGMENT,
    min_size=1,
    max_size=5,
).map(".".join)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("tool.result", "tool.result"),
        ("events.timer.fired", "events.timer.fired"),
        ("  work.wait.resolved  ", "work.wait.resolved"),
    ],
)
def test_parse_message_name_accepts_structured_names(raw: str, expected: str) -> None:
    parsed = parse_message_name(raw)

    assert isinstance(parsed, str)
    assert parsed == expected


@pytest.mark.parametrize("raw", ["", ".message", "domain.", "domain", "a..b", "a .b"])
def test_parse_message_name_rejects_invalid_names(raw: str) -> None:
    with pytest.raises(ValueError, match="parse_message_name"):
        parse_message_name(raw)


@given(
    domain=_MESSAGE_SEGMENT,
    name=_STRUCTURED_NAME,
)
def test_parse_message_name_is_stable_for_valid_structured_names(
    domain: str,
    name: str,
) -> None:
    raw = f"{domain}.{name}"

    parsed = parse_message_name(raw)

    assert parsed == MessageName(raw)
