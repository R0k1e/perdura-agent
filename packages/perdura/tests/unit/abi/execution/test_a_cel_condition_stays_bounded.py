"""A bounded CEL condition stays bounded and thread-safe.

A condition nested past the depth bound is refused as too complex, and
evaluating many conditions leaves the caller's recursion limit and every
thread's own binding intact.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from perdura.abi.execution.done_when import (
    MAX_CONDITION_UTF8_BYTES,
    CelCondition,
    ConditionRejection,
    evaluate_condition,
)
from returns.result import Success

# A recursion limit no one else sets: neither the interpreter default (1000)
# nor the one cel-python's Environment constructor writes (2500), so a CEL
# operation that rewrites the process-global limit cannot pass unnoticed.
_CALLER_RECURSION_LIMIT = 1237


@pytest.fixture
def caller_recursion_limit() -> Iterator[int]:
    original_limit = sys.getrecursionlimit()
    sys.setrecursionlimit(_CALLER_RECURSION_LIMIT)
    try:
        yield _CALLER_RECURSION_LIMIT
    finally:
        sys.setrecursionlimit(original_limit)


def _nested_past_the_depth_bound(nesting: int) -> str:
    expression = f"message.gist.k == {'(' * nesting}1{')' * nesting}"
    assert len(expression.encode("utf-8")) <= MAX_CONDITION_UTF8_BYTES
    return expression


def _message_with(value: int) -> dict[str, object]:
    return {"message": {"meta": {"name": "probe"}, "gist": {"k": value}}}


@pytest.mark.parametrize("nesting", (300, 2000))
def test_a_bounded_condition_nested_past_the_depth_bound_is_too_complex(
    nesting: int,
    caller_recursion_limit: int,
) -> None:
    expression = _nested_past_the_depth_bound(nesting)

    with pytest.raises(ValueError, match=ConditionRejection.TOO_COMPLEX.value):
        CelCondition(expression=expression)

    assert sys.getrecursionlimit() == caller_recursion_limit


def test_repeated_conditions_keep_the_callers_recursion_limit_and_results(
    caller_recursion_limit: int,
) -> None:
    conditions = [
        CelCondition(expression=f"message.gist.k == {value % 5}")
        for value in range(200)
    ]
    outcomes = [
        evaluate_condition(condition, _message_with(value % 5))
        for value, condition in enumerate(conditions)
    ]

    assert conditions[0] == conditions[5] == conditions[195]
    assert outcomes == [Success(True)] * 200
    assert sys.getrecursionlimit() == caller_recursion_limit


def test_conditions_evaluated_on_many_threads_each_read_their_own_binding(
    caller_recursion_limit: int,
) -> None:
    def evaluate_own(value: int) -> list[object]:
        condition = CelCondition(expression=f"message.gist.k == {value}")
        return [evaluate_condition(condition, _message_with(value)) for _ in range(100)]

    # A one-microsecond switch interval interleaves the threads inside each
    # evaluation; at the default interval they rarely overlap and a shared,
    # racing Environment would go unnoticed.
    original_switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            per_thread = list(pool.map(evaluate_own, range(8)))
    finally:
        sys.setswitchinterval(original_switch_interval)

    assert per_thread == [[Success(True)] * 100] * 8
    assert sys.getrecursionlimit() == caller_recursion_limit
