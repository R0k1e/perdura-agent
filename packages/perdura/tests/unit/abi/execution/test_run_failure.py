"""RunFailed reason is one line of at most 200 characters after strip."""

from __future__ import annotations

import pytest
from perdura.abi.execution.run_failure import RunFailed
from perdura.plugins.tool.docs import MAN_SUMMARY_LINE_CHARS


def test_run_failed_rejects_a_newline() -> None:
    with pytest.raises(ValueError, match="one line"):
        RunFailed("first line\nsecond line")


def test_run_failed_rejects_201_characters() -> None:
    with pytest.raises(ValueError, match="200 characters"):
        RunFailed("a" * 201)


def test_run_failed_accepts_one_line_of_200_characters() -> None:
    reason = "a" * 200
    failure = RunFailed(f"  {reason}  ")
    assert failure.reason == reason


def test_run_failed_class_page_first_line_fits() -> None:
    first = (RunFailed.__doc__ or "").splitlines()[0].strip()
    assert first
    assert len(first) <= MAN_SUMMARY_LINE_CHARS
