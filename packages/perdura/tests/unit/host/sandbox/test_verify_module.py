"""One ``verify`` call compares one case.

The comparison authority is ``run_verify``. A mismatch raises
``CheckFailed`` and leaves the difference on the report. The Agent sentence
does not carry the expected or actual values; another branch owns the
``step.report`` sentence those values must not be pasted into.
"""

from __future__ import annotations

import pytest
from perdura.abi.execution.expected_failure import expected_failure_sentence
from perdura.abi.execution.verification import (
    RERUN_REMEDY,
    CheckFailed,
    VerifyCaseReport,
    run_verify,
)

_EXPECTED = "expected-token-alpha"
_ACTUAL = "actual-token-beta"


def test_one_call_compares_one_case_and_prints_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[object] = []

    def add(left: int, right: int) -> int:
        seen.append((left, right))
        return left + right

    report = run_verify("sum", add, {"args": [2, 3], "expected": 5})

    assert isinstance(report, VerifyCaseReport)
    assert report.passed is True
    assert report.difference == ""
    assert report.label == "sum"
    assert seen == [(2, 3)]
    assert capsys.readouterr().out == ""


def test_a_mismatch_keeps_the_difference_on_the_report() -> None:
    with pytest.raises(CheckFailed) as raised:
        run_verify(
            "title",
            lambda: _ACTUAL,
            {"args": [], "expected": _EXPECTED},
        )

    report = raised.value.report
    assert isinstance(report, VerifyCaseReport)
    assert report.passed is False
    assert report.difference
    assert _EXPECTED in report.expected
    assert _ACTUAL in report.actual
    sentence = expected_failure_sentence(raised.value)
    assert sentence is not None
    assert sentence.endswith(RERUN_REMEDY)
    assert _EXPECTED not in sentence
    assert _ACTUAL not in sentence


def test_a_mapping_mismatch_names_the_first_difference() -> None:
    with pytest.raises(CheckFailed) as raised:
        run_verify(
            "row",
            lambda: {"name": "beta"},
            {"args": [], "expected": {"name": "alpha"}},
        )

    assert "name" in raised.value.report.difference


def test_verify_refuses_a_world_call_inside_fn() -> None:
    async def fetch() -> int:
        return 1

    def start() -> object:
        async def inner() -> int:
            return 1

        return inner()

    with pytest.raises(ValueError, match="world calls stay outside"):
        run_verify("fetch", fetch, {"args": [], "expected": 1})
    with pytest.raises(ValueError, match="world calls stay outside"):
        run_verify("start", start, {"args": [], "expected": 1})


def test_a_case_must_carry_one_args_list_and_one_expected_value() -> None:
    with pytest.raises(ValueError, match="args and expected"):
        run_verify("row", lambda: 1, {"expected": 1})
    with pytest.raises(ValueError, match="list"):
        run_verify("row", lambda value: value, {"args": (1,), "expected": 1})
