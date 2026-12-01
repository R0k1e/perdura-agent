from __future__ import annotations

import logging

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.primitive.logging import (
    DEFAULT_DEPENDENCY_LOG_LEVEL,
    DEFAULT_LOG_LEVEL,
    LogLevel,
    more_permissive,
    normalize_log_level,
    severity_rank,
)

_WHITESPACE = st.sampled_from(["", " ", "  ", "\t", "\n"])
_LEVELS = st.sampled_from(tuple(LogLevel))


@given(configured_level=st.one_of(st.none(), st.text()))
def test_level_resolution_always_yields_a_member(configured_level: str | None) -> None:
    assert normalize_log_level(configured_level) in tuple(LogLevel)


@given(level=_LEVELS, leading=_WHITESPACE, trailing=_WHITESPACE, lowered=st.booleans())
def test_level_resolution_round_trips_every_member(
    level: LogLevel,
    leading: str,
    trailing: str,
    lowered: bool,
) -> None:
    rendered = level.value.lower() if lowered else level.value
    assert normalize_log_level(f"{leading}{rendered}{trailing}") is level


@given(configured_level=st.text())
def test_unknown_level_resolves_to_the_default(configured_level: str) -> None:
    if configured_level.strip().upper() in LogLevel.__members__:
        return
    assert normalize_log_level(configured_level) is DEFAULT_LOG_LEVEL


def test_absent_configuration_resolves_to_the_default() -> None:
    assert normalize_log_level(None) is DEFAULT_LOG_LEVEL
    assert DEFAULT_LOG_LEVEL is LogLevel.INFO
    assert DEFAULT_DEPENDENCY_LOG_LEVEL is LogLevel.WARNING


def test_severity_rank_orders_levels_by_increasing_severity() -> None:
    ordered = (
        LogLevel.TRACE,
        LogLevel.DEBUG,
        LogLevel.INFO,
        LogLevel.SUCCESS,
        LogLevel.WARNING,
        LogLevel.ERROR,
        LogLevel.CRITICAL,
    )
    ranks = [severity_rank(level) for level in ordered]
    assert ranks == sorted(ranks)
    assert len(set(ranks)) == len(ranks)


@pytest.mark.parametrize(
    ("level", "standard_level"),
    [
        (LogLevel.DEBUG, logging.DEBUG),
        (LogLevel.INFO, logging.INFO),
        (LogLevel.WARNING, logging.WARNING),
        (LogLevel.ERROR, logging.ERROR),
        (LogLevel.CRITICAL, logging.CRITICAL),
    ],
)
def test_severity_rank_matches_the_standard_library_numbering(
    level: LogLevel,
    standard_level: int,
) -> None:
    assert severity_rank(level) == standard_level


@given(left=_LEVELS, right=_LEVELS)
def test_more_permissive_selects_the_lower_severity(
    left: LogLevel,
    right: LogLevel,
) -> None:
    chosen = more_permissive(left, right)
    assert severity_rank(chosen) == min(severity_rank(left), severity_rank(right))
    assert chosen in {left, right}
    assert more_permissive(right, left) is chosen or severity_rank(
        more_permissive(right, left)
    ) == severity_rank(chosen)


@given(level=_LEVELS)
def test_more_permissive_is_idempotent(level: LogLevel) -> None:
    assert more_permissive(level, level) is level


def test_string_comparison_would_disagree_with_severity_order() -> None:
    # LogLevel is a StrEnum, so ordering by value is lexical and wrong here;
    # this pins that callers must go through severity_rank.
    assert LogLevel.ERROR.value < LogLevel.WARNING.value
    assert severity_rank(LogLevel.ERROR) > severity_rank(LogLevel.WARNING)
