from __future__ import annotations

import pytest
from perdura.abi.execution.long_text import (
    LONG_TEXT_KEY,
    LongTextMarker,
    LongTextMarkerBody,
    parse_long_text_marker,
)
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from pydantic import ValidationError


def _marker() -> LongTextMarker:
    return LongTextMarker(
        long_text=LongTextMarkerBody(
            ref=PythonValueRef(python_value_id=PythonValueId("a" * 64)),
            total_characters=32_001,
            display="head",
        )
    )


def test_a_long_text_marker_is_a_single_key_object() -> None:
    dumped = _marker().model_dump(mode="json")

    assert tuple(dumped) == (LONG_TEXT_KEY,)
    assert parse_long_text_marker(dumped) == _marker()


def test_parse_long_text_marker_ignores_an_inline_string() -> None:
    assert parse_long_text_marker("x" * 32_001) is None
    assert parse_long_text_marker({"stdout": "x" * 32_001}) is None


def test_parse_long_text_marker_ignores_an_object_that_only_resembles_the_key() -> None:
    assert parse_long_text_marker({LONG_TEXT_KEY: "not a body"}) is None


def test_a_long_text_marker_refuses_extra_keys() -> None:
    with pytest.raises(ValidationError):
        LongTextMarker.model_validate(
            {LONG_TEXT_KEY: _marker().long_text.model_dump(mode="json"), "extra": 1}
        )
