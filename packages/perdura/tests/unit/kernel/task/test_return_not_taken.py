"""Return refusal values, stable diagnostic signatures and validated causes."""

from __future__ import annotations

import pytest
from perdura.abi.execution.canonical_code import (
    ReturnConstruct,
    ReturnConstructKind,
    ReturnNotTaken,
    ReturnNotTakenReason,
)
from perdura.abi.execution.value_preview import python_value_text
from perdura.kernel.execution.return_not_taken import (
    return_not_taken_summary,
    value_row_text,
)


def _name(name: str) -> ReturnConstruct:
    return ReturnConstruct(kind=ReturnConstructKind.NAME, name=name)


def _call(name: str | None) -> ReturnConstruct:
    return ReturnConstruct(kind=ReturnConstructKind.CALL, name=name)


def test_the_value_row_keeps_the_label_and_complete_value() -> None:
    text = python_value_text(["x" * 50] * 20)

    row = value_row_text(2, text)

    assert row.endswith(text)


@pytest.mark.parametrize("reason", list(ReturnNotTakenReason))
def test_the_developer_summary_is_one_signature_per_line_and_reason(
    reason: ReturnNotTakenReason,
) -> None:
    """The summary takes no value, so a repeat with another value still repeats."""

    assert return_not_taken_summary(5, reason) == return_not_taken_summary(5, reason)
    assert return_not_taken_summary(5, reason) != return_not_taken_summary(6, reason)


def test_each_condition_has_its_own_developer_summary() -> None:
    """Two conditions are two observations; one condition repeated is one."""

    summaries = {return_not_taken_summary(5, reason) for reason in ReturnNotTakenReason}

    assert len(summaries) == len(ReturnNotTakenReason)


@pytest.mark.parametrize(
    ("reason", "constructs"),
    [
        (ReturnNotTakenReason.PRODUCED_VALUE, ()),
        (ReturnNotTakenReason.PRODUCED_VALUE, (_name("rows"),)),
        (ReturnNotTakenReason.NAME_FROM_THIS_STEP, ()),
        (ReturnNotTakenReason.NAME_FROM_THIS_STEP, (_call("len"),)),
        (ReturnNotTakenReason.UNREAD_OUTPUT, (_call("len"),)),
        (ReturnNotTakenReason.NOT_LAST_STATEMENT, (_name("rows"),)),
    ],
)
def test_a_cause_carries_only_the_constructs_of_its_reason(
    reason: ReturnNotTakenReason, constructs: tuple[ReturnConstruct, ...]
) -> None:
    with pytest.raises(ValueError):
        ReturnNotTaken(reason=reason, constructs=constructs)
