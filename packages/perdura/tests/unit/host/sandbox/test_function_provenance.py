"""When a Step advances a function's ``last_modified_step_id``.

The comparison is a fingerprint of the code object's semantic content, so a
function rewritten under an unchanged signature advances -- including the edits
a bytecode-only fingerprint was measured to miss: a literal, a called name, a
parameter list. Only position is excluded, so a comment or a blank line does
not advance the field, and neither does a value captured on the function object
rather than written into its code.
"""

from __future__ import annotations

import types

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.runtime.sandbox.function_provenance import (
    ObservedFunction,
    StampedFunction,
    function_body_fingerprint,
    stamp_function_provenance,
)
from perdura.primitive.identities import StepId

_PUBLIC_PATHS = st.sampled_from(["a", "b", "c"])
_SIGNATURES = st.sampled_from(["(x)", "(x, y)", "()"])
_FINGERPRINTS = st.sampled_from(["body-1", "body-2", "body-3"])
_ROUND = st.dictionaries(
    keys=_PUBLIC_PATHS,
    values=st.tuples(_SIGNATURES, st.text(max_size=10), _FINGERPRINTS),
    max_size=3,
)
_ROUNDS = st.lists(_ROUND, min_size=1, max_size=8)


@given(rounds=_ROUNDS)
def test_provenance_carries_forward_or_advances_per_round(
    rounds: list[dict[str, tuple[str, str, str]]],
) -> None:
    step_ids = [StepId(f"step-{index}") for index in range(len(rounds))]
    stamped_by_round: list[dict[str, StampedFunction]] = []
    previous: tuple[StampedFunction, ...] = ()
    for index, round_data in enumerate(rounds):
        observed = tuple(
            ObservedFunction(
                public_path=public_path,
                signature=signature,
                documentation_summary=documentation_summary,
                body_fingerprint=body_fingerprint,
                is_coroutine=False,
            )
            for public_path, (
                signature,
                documentation_summary,
                body_fingerprint,
            ) in sorted(round_data.items())
        )
        stamped = stamp_function_provenance(
            previous=previous,
            observed=observed,
            step_id=step_ids[index],
        )
        stamped_by_path = {function.public_path: function for function in stamped}
        stamped_by_round.append(stamped_by_path)

        for public_path, (signature, _summary, fingerprint) in round_data.items():
            prior = stamped_by_round[index - 1].get(public_path) if index > 0 else None
            current = stamped_by_path[public_path]
            assert current.signature == signature
            if prior is None:
                assert current.created_step_id == step_ids[index]
                assert current.last_modified_step_id == step_ids[index]
                continue
            assert current.created_step_id == prior.created_step_id
            if prior.body_fingerprint == fingerprint:
                assert current.last_modified_step_id == prior.last_modified_step_id
                continue
            assert current.last_modified_step_id == step_ids[index]

        previous = stamped


def _observed(
    public_path: str, signature: str, summary: str, fingerprint: str
) -> ObservedFunction:
    return ObservedFunction(
        public_path=public_path,
        signature=signature,
        documentation_summary=summary,
        body_fingerprint=fingerprint,
        is_coroutine=False,
    )


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3"),
    [
        pytest.param(
            "step-1",
            "(x)",
            "body-2",
            id="a_rewritten_body_advances_last_modified_under_an_unchanged_signature",
        ),
        pytest.param(
            "step-0",
            "(x, y=2)",
            "body-1",
            id="a_signature_change_the_bytecode_does_not_encode_does_not_advance",
        ),
    ],
)
def test_a_rewritten_body_advances_last_modified_under_an_unchanged_signature(
    case_value_1: str, case_value_2: str, case_value_3: str
) -> None:
    first = stamp_function_provenance(
        previous=(),
        observed=(_observed("f", "(x)", "doc", "body-1"),),
        step_id=StepId("step-0"),
    )
    second = stamp_function_provenance(
        previous=first,
        observed=(_observed("f", case_value_2, "doc", case_value_3),),
        step_id=StepId("step-1"),
    )
    assert second[0].created_step_id == "step-0"
    assert second[0].last_modified_step_id == case_value_1


def test_function_absent_then_reintroduced_is_treated_as_newly_created() -> None:
    first = stamp_function_provenance(
        previous=(),
        observed=(_observed("f", "(x)", "doc", "body-1"),),
        step_id=StepId("step-0"),
    )
    # "f" is absent from the observation at step-1 (e.g. deleted by agent code).
    second = stamp_function_provenance(
        previous=first,
        observed=(),
        step_id=StepId("step-1"),
    )
    assert second == ()
    # "f" reappears at step-2 -- treated as newly introduced, not as a survivor
    # of its step-0 incarnation.
    third = stamp_function_provenance(
        previous=second,
        observed=(_observed("f", "(x)", "doc", "body-1"),),
        step_id=StepId("step-2"),
    )
    assert third[0].created_step_id == "step-2"
    assert third[0].last_modified_step_id == "step-2"


def test_new_function_without_an_active_step_id_is_rejected() -> None:
    with pytest.raises(ValueError, match="requires an active step_id"):
        stamp_function_provenance(
            previous=(),
            observed=(_observed("f", "(x)", "doc", "body-1"),),
            step_id=None,
        )


def test_unchanged_functions_do_not_require_a_step_id() -> None:
    first = stamp_function_provenance(
        previous=(),
        observed=(_observed("f", "(x)", "doc", "body-1"),),
        step_id=StepId("step-0"),
    )
    second = stamp_function_provenance(
        previous=first,
        observed=(_observed("f", "(x)", "doc2", "body-1"),),
        step_id=None,
    )
    assert second[0].created_step_id == "step-0"
    assert second[0].last_modified_step_id == "step-0"
    assert second[0].documentation_summary == "doc2"


def connect(timeout: int) -> int:
    """Stand in for whatever an Agent's helper actually calls."""

    return timeout


def foo(value: int) -> int:
    return value


def bar(value: int) -> int:
    return -value


def _compiled_function(
    source: str, *, filename: str, leading_blank_lines: int
) -> types.FunctionType:
    """Compile one `def` at a chosen file and line, without executing a module."""

    module = compile("\n" * leading_blank_lines + source, filename, "exec")
    definition = next(
        constant
        for constant in module.co_consts
        if isinstance(constant, types.CodeType)
    )
    return types.FunctionType(definition, {})


def test_a_rewritten_body_changes_the_fingerprint() -> None:
    def greet(name: str) -> str:
        return "hi " + name

    def rewritten(name: str) -> str:
        return "hi " + name.upper()

    assert function_body_fingerprint(greet) != function_body_fingerprint(rewritten)


def test_a_literal_edit_changes_the_fingerprint() -> None:
    """`timeout=5 -> timeout=10`: a constant, which `co_code` addresses by index."""

    def call_with_five() -> int:
        return connect(timeout=5)

    def call_with_ten() -> int:
        return connect(timeout=10)

    assert function_body_fingerprint(call_with_five) != function_body_fingerprint(
        call_with_ten
    )


def test_a_called_name_edit_changes_the_fingerprint() -> None:
    """`foo(x) -> bar(x)`: a global name, which `co_code` addresses by index."""

    def call_foo(value: int) -> int:
        return foo(value)

    def call_bar(value: int) -> int:
        return bar(value)

    assert function_body_fingerprint(call_foo) != function_body_fingerprint(call_bar)


def test_a_parameter_list_edit_changes_the_fingerprint() -> None:
    """`def f(x) -> def f(x, y)` with the body unchanged.

    Regression guard: the superseded signature rule caught this one, and no
    replacement predicate may lose it.
    """

    def one_parameter(x: int) -> int:
        del x
        return 1

    def two_parameters(x: int, y: int) -> int:
        del x
        return 1

    assert function_body_fingerprint(one_parameter) != function_body_fingerprint(
        two_parameters
    )


def test_a_docstring_edit_changes_the_fingerprint() -> None:
    """A docstring is rendered as `documentation_summary`, so it is the body."""

    def documented(value: int) -> int:
        """Original prose."""

        return value

    def redocumented(value: int) -> int:
        """Rewritten prose."""

        return value

    assert function_body_fingerprint(documented) != function_body_fingerprint(
        redocumented
    )


def test_a_comment_or_whitespace_edit_keeps_the_fingerprint() -> None:
    def greet(name: str) -> str:
        return "hi " + name

    def commented(name: str) -> str:
        # The same body, written with a comment and a blank line in it.

        return "hi " + name

    assert function_body_fingerprint(greet) == function_body_fingerprint(commented)


def test_a_default_only_difference_keeps_the_fingerprint() -> None:
    def greet(name: str, greeting: str = "hi") -> str:
        return greeting + name

    def greet_differently(name: str, greeting: str = "yo") -> str:
        return greeting + name

    assert function_body_fingerprint(greet) == function_body_fingerprint(
        greet_differently
    )


def test_a_closure_only_difference_keeps_the_fingerprint() -> None:
    def build(prefix: str) -> types.FunctionType:
        def greet(name: str) -> str:
            return prefix + name

        return greet

    assert function_body_fingerprint(build("hi ")) == function_body_fingerprint(
        build("hello ")
    )


_NESTED_SOURCE = (
    "def outer(value):\n"
    "    def inner(item):\n"
    "        return item + 1\n"
    "    return inner(value)\n"
)
_NESTED_SOURCE_REWRITTEN_INNER = _NESTED_SOURCE.replace("item + 1", "item + 2")


def test_the_same_source_fingerprints_alike_from_any_file_or_line() -> None:
    """A nested code object carries its own filename and first line.

    Hashing its representation would make an unedited function look modified as
    soon as it moved down the file, so it is digested by the same rule instead.
    """

    here = _compiled_function(_NESTED_SOURCE, filename="<agent>", leading_blank_lines=0)
    moved = _compiled_function(
        _NESTED_SOURCE, filename="<somewhere-else>", leading_blank_lines=7
    )

    assert function_body_fingerprint(here) == function_body_fingerprint(moved)


def test_a_rewritten_nested_body_changes_the_fingerprint() -> None:
    """The recursion is real: an inner function's body reaches the fingerprint."""

    outer = _compiled_function(
        _NESTED_SOURCE, filename="<agent>", leading_blank_lines=0
    )
    rewritten_inner = _compiled_function(
        _NESTED_SOURCE_REWRITTEN_INNER, filename="<agent>", leading_blank_lines=0
    )

    assert function_body_fingerprint(outer) != function_body_fingerprint(
        rewritten_inner
    )
