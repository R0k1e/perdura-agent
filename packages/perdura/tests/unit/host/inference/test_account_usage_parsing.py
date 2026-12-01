"""Invariants of the primitives every provider usage fetcher reads payloads with."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta, timezone

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.provider import (
    format_usage_plan_label,
    parse_usage_number,
    parse_usage_timestamp,
)

_FINITE_FLOATS = st.floats(allow_nan=False, allow_infinity=False, width=32)


@given(_FINITE_FLOATS)
def test_a_number_and_its_decimal_text_are_the_same_figure(value: float) -> None:
    assert parse_usage_number(value) == parse_usage_number(repr(value))


@given(st.integers(min_value=-(10**12), max_value=10**12))
def test_an_integer_survives_as_a_float(value: int) -> None:
    assert parse_usage_number(value) == float(value)


@given(st.booleans())
def test_a_flag_is_never_a_figure(value: bool) -> None:
    assert parse_usage_number(value) is None


@given(st.text().filter(lambda text: not _is_numeric(text)))
def test_text_that_is_not_a_number_never_parses(value: str) -> None:
    assert parse_usage_number(value) is None


def _is_numeric(text: str) -> bool:
    # Strip before parsing exactly as parse_usage_number does. `float` accepts
    # only ASCII whitespace around a figure while `str.strip` also removes the
    # C0 separators, so an oracle that skipped the strip would call "0\x1f"
    # non-numeric and then be contradicted by the tolerant parse it models.
    try:
        parsed = float(text.strip())
    except ValueError:
        return False
    return not (math.isnan(parsed) or math.isinf(parsed))


def test_undefined_figures_are_absent_rather_than_nan() -> None:
    assert parse_usage_number(float("nan")) is None
    assert parse_usage_number(float("inf")) is None
    assert parse_usage_number("nan") is None
    assert parse_usage_number(None) is None
    assert parse_usage_number("") is None
    assert parse_usage_number({"balance": 1}) is None


@given(
    st.datetimes(
        min_value=datetime(2000, 1, 1),
        max_value=datetime(2100, 1, 1),
        timezones=st.just(UTC),
    )
)
def test_an_iso_instant_round_trips_to_its_epoch_seconds(moment: datetime) -> None:
    assert parse_usage_timestamp(moment.isoformat()) == moment.timestamp()


@given(st.floats(min_value=0.0, max_value=4e9, allow_nan=False))
def test_an_epoch_number_is_already_the_instant(value: float) -> None:
    assert parse_usage_timestamp(value) == value


def test_a_naive_instant_is_read_as_utc() -> None:
    naive = "2026-08-07T10:29:59.511410"
    aware = "2026-08-07T10:29:59.511410+00:00"

    assert parse_usage_timestamp(naive) == parse_usage_timestamp(aware)


def test_a_zulu_instant_is_the_same_instant_as_its_offset_spelling() -> None:
    assert parse_usage_timestamp("2026-08-07T10:29:59Z") == parse_usage_timestamp(
        "2026-08-07T10:29:59+00:00"
    )


def test_an_offset_instant_keeps_its_offset() -> None:
    east = datetime(2026, 8, 7, 10, 0, tzinfo=timezone(timedelta(hours=8)))

    assert parse_usage_timestamp(east.isoformat()) == east.timestamp()


def test_unparsable_instants_are_absent() -> None:
    assert parse_usage_timestamp("resets soon") is None
    assert parse_usage_timestamp(None) is None
    assert parse_usage_timestamp(True) is None
    assert parse_usage_timestamp("") is None


def test_a_plan_slug_reads_as_a_label() -> None:
    assert format_usage_plan_label("pro") == "Pro"
    assert format_usage_plan_label("claude_max_20x") == "Claude Max 20x"
    assert format_usage_plan_label("team-premium") == "Team Premium"


def test_an_absent_plan_has_no_label() -> None:
    assert format_usage_plan_label(None) is None
    assert format_usage_plan_label("") is None
    assert format_usage_plan_label("   ") is None


@given(st.text(alphabet=st.characters(min_codepoint=97, max_codepoint=122), min_size=1))
def test_a_single_lowercase_word_is_capitalized(word: str) -> None:
    assert format_usage_plan_label(word) == word.capitalize()
