"""The one authority that states an expected failure (EXPFAIL-AUTH-001/SHAPE-001).

An exception type states its own Agent sentence from typed fields; the reader
answers `None` for every other exception, so expectedness is a fact about the
type. A `SyscallError` built any other way is not expected and states the
sentence its producer chose.
"""

from __future__ import annotations

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import (
    bound_text,
    build_syscall_error,
    expected_failure_sentence,
    expected_syscall_error,
    quoted_goal,
)
from perdura.abi.execution.syscall import SyscallError, SyscallErrorCategory
from perdura.abi.execution.tool_outcome import ToolRaised
from perdura.abi.tool.results import failure_was_reported, mark_failure_reported


class _StatesItself(Exception):
    @property
    def agent_sentence(self) -> str:
        return "The thing refused for a reason the Agent can act on."


def _fields() -> dict[str, object]:
    return {
        "category": SyscallErrorCategory.VALIDATION,
        "code": "some_refusal",
        "summary": "developer_function: refused; key=value",
        "agent_sentence": "The producer's own sentence.",
        "details": {"adapter": "TestProvider"},
    }


def test_the_reader_answers_only_for_a_type_that_states_itself() -> None:
    assert expected_failure_sentence(_StatesItself()) == (
        "The thing refused for a reason the Agent can act on."
    )
    assert expected_failure_sentence(KeyError("k")) is None


def test_an_expected_failure_states_its_sentence_and_keeps_the_developer_text() -> None:
    error = build_syscall_error(_StatesItself(), **_fields())  # type: ignore[arg-type]

    assert error.expected is True
    assert (
        error.agent_sentence == "The thing refused for a reason the Agent can act on."
    )
    assert error.developer.summary == "developer_function: refused; key=value"
    assert error.details == {"adapter": "TestProvider"}


def test_any_other_exception_is_unexpected_by_construction() -> None:
    error = build_syscall_error(KeyError("k"), **_fields())  # type: ignore[arg-type]

    assert error.expected is False
    assert error.agent_sentence == "The producer's own sentence."


def test_an_error_built_without_the_constructor_is_never_expected() -> None:
    error = SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code="anything",  # type: ignore[arg-type]
        developer=DeveloperDiagnostic(summary="developer text"),
        agent_sentence="developer text",
        details={},
    )

    assert error.expected is False
    assert error.agent_sentence == "developer text"


def test_the_explicit_constructor_marks_the_sentence_it_is_given() -> None:
    fields = _fields()
    del fields["agent_sentence"]
    error = expected_syscall_error("One sentence.", **fields)  # type: ignore[arg-type]

    assert (error.expected, error.agent_sentence) == (True, "One sentence.")


def test_free_text_is_collapsed_and_a_cut_is_marked() -> None:
    assert bound_text("one   two\nthree", 50) == "one two three"
    # Cut on a word boundary: the partial third word is dropped whole, and the
    # cut is marked.
    cut = bound_text("alpha beta gamma delta", 12)
    assert cut == "alpha beta…"


def test_a_goal_is_named_quoted_and_bounded() -> None:
    assert quoted_goal("ship it") == '"ship it"'
    long_goal = "word " * 40
    assert quoted_goal(long_goal).endswith('…"')


def test_a_reported_failure_is_proven_by_the_exception_object_itself() -> None:
    reported = _StatesItself()
    assert failure_was_reported(reported) is False

    mark_failure_reported(reported)
    assert failure_was_reported(reported) is True

    try:
        raise RuntimeError("wrapped") from reported
    except RuntimeError as wrapper:
        assert failure_was_reported(wrapper) is False


def test_a_tool_raise_may_carry_the_sentence_a_sandbox_local_failure_states() -> None:
    raised = ToolRaised(
        exception_type="CheckFailed",
        developer=DeveloperDiagnostic(summary="CheckFailed('...')"),
        agent_sentence="check failed",
        expected=True,
    )
    assert (raised.agent_sentence, raised.expected) == ("check failed", True)
