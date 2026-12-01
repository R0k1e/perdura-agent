"""Registration of a wait condition refuses a member ``message`` does not have.

The ``message`` binding a wait evaluates is ``{meta, gist}``. An expression
whose direct access on ``message`` names anything else can never match, so
registration refuses it and states the two members that exist. A condition
persisted before that binding changed still loads, because loading is not
registration.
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
    MessageConditionValidationError,
    evaluate_condition,
    validate_message_condition,
)
from returns.result import Success

# A recursion limit no one else sets: neither the interpreter default (1000)
# nor the one cel-python's Environment constructor writes (2500), so a CEL
# operation that rewrites the process-global limit cannot pass unnoticed.
_CALLER_RECURSION_LIMIT = 1237

_ACCEPTED = (
    'message.meta.name == "x"',
    "message.gist.k == 1",
    "has(message.gist.k)",
    'message["meta"].name == "x"',
    '"gist" in message',
    'message.meta.name == "x" && has(message.gist.subscription_id)',
    # Deeper paths depend on which Message arrives; only the direct member counts.
    "message.gist.data.anything == 1",
    "message.meta.no_such_field == 1",
    # Not statically resolvable, so it is not judged.
    'message[["meta", "gist"][0]].name == "x"',
    "message.gist.items.exists(message, message.k == 1)",
)

_REFUSED = (
    'message.name == "x"',
    "message.data.k == 1",
    'message.id == "x"',
    'message["data"].k == 1',
    '"data" in message',
    "has(message.data.k)",
    'message.meta.name == "x" || message.id == "y"',
    "message.gist.items.exists(i, i == message.data)",
)


@pytest.mark.parametrize("expression", _ACCEPTED)
def test_registration_accepts_an_expression_that_reads_meta_or_gist(
    expression: str,
) -> None:
    condition = validate_message_condition(expression)

    assert condition == CelCondition(expression=expression)


@pytest.mark.parametrize("expression", _REFUSED)
def test_registration_refuses_a_member_the_message_does_not_have(
    expression: str,
) -> None:
    with pytest.raises(MessageConditionValidationError) as refusal:
        validate_message_condition(expression)

    assert refusal.value.rejection is ConditionRejection.BINDING_INVALID
    assert refusal.value.expression == expression
    assert "meta" in refusal.value.detail
    assert "gist" in refusal.value.detail
    assert "meta" in str(refusal.value)
    assert "gist" in str(refusal.value)


def test_the_refusal_names_the_member_the_expression_used() -> None:
    with pytest.raises(MessageConditionValidationError) as refusal:
        validate_message_condition("message.data.k == 1")

    assert "data" in refusal.value.detail


def test_the_contract_the_refusal_states_names_meta_and_gist() -> None:
    with pytest.raises(MessageConditionValidationError) as refusal:
        validate_message_condition("1 == 1")

    assert "meta" in str(refusal.value)
    assert "gist" in str(refusal.value)


@pytest.mark.parametrize(
    "expression",
    ("message.data.x == 1", 'message.id == "x"', 'message.name == "x"'),
)
def test_a_condition_persisted_before_the_binding_changed_still_loads(
    expression: str,
) -> None:
    loaded = CelCondition(expression=expression)

    assert loaded.expression == expression
    with pytest.raises(MessageConditionValidationError):
        validate_message_condition(expression)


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

    with pytest.raises(MessageConditionValidationError) as refusal:
        validate_message_condition(expression)

    assert refusal.value.rejection is ConditionRejection.TOO_COMPLEX
    assert sys.getrecursionlimit() == caller_recursion_limit


def test_repeated_conditions_keep_the_callers_recursion_limit_and_results(
    caller_recursion_limit: int,
) -> None:
    conditions = [
        validate_message_condition(f"message.gist.k == {value % 5}")
        for value in range(200)
    ]
    outcomes = [
        evaluate_condition(condition, _message_with(value % 5))
        for value, condition in enumerate(conditions)
        if condition is not None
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
