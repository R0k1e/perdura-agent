"""The one authority that states an expected failure to the Agent.

An **expected failure** is a typed refusal or error the domain itself defines and
words: an MCP tool's own error, a failed `verify`, a wait
refused by WorkItem rules, a permission denial. Its exception type owns a typed
`agent_sentence`, computed from the facts it already holds. Everything else -- a
Python `KeyError`, an argument-binding refusal -- is unexpected, and keeps the
developer text that locates a bug.

Expectedness is a fact about the exception's type and nothing else. Every
`SyscallError` states a sentence; one an expected failure did not word is
unexpected by construction.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.primitive.text import clip_cell
from pydantic import JsonValue

GOAL_LIMIT = 80
"""A WorkItem's goal is named in a sentence at most this many characters long."""


@runtime_checkable
class ExpectedFailure(Protocol):
    """An exception type that states its own Agent sentence from typed fields."""

    @property
    def agent_sentence(self) -> str: ...


def expected_failure_sentence(error: BaseException) -> str | None:
    """The sentence an expected failure states, or `None` for any other exception."""

    if isinstance(error, ExpectedFailure):
        sentence = error.agent_sentence
        return sentence if sentence.strip() else None
    return None


def expected_syscall_error(
    sentence: str,
    *,
    category: SyscallErrorCategory,
    code: SyscallErrorCode,
    summary: str,
    details: JsonValue,
) -> SyscallError:
    """The sole constructor of an expected `SyscallError`.

    `summary` and `details` keep the developer text; `sentence` is what the
    Agent reads.
    """

    return SyscallError(
        category=category,
        code=code,
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=sentence,
        expected=True,
        details=details,
    )


def build_syscall_error(
    error: BaseException,
    *,
    category: SyscallErrorCategory,
    code: SyscallErrorCode,
    summary: str,
    agent_sentence: str,
    details: JsonValue,
) -> SyscallError:
    """Build the `SyscallError` for one raised exception.

    An `ExpectedFailure` states itself; any other exception states
    `agent_sentence`, the one its producer chose, with `expected` false.
    """

    sentence = expected_failure_sentence(error)
    if sentence is None:
        return SyscallError(
            category=category,
            code=code,
            developer=DeveloperDiagnostic(summary=summary),
            agent_sentence=agent_sentence,
            details=details,
        )
    return expected_syscall_error(
        sentence, category=category, code=code, summary=summary, details=details
    )


def bound_text(text: str, limit: int) -> str:
    """Collapse whitespace and cut at a word boundary within `limit`, marking a cut."""

    return clip_cell(" ".join(text.split()), limit, at_word=True)


def quoted_goal(goal: str) -> str:
    """A WorkItem named by its goal, in double quotes, bounded and marked when cut."""

    return f'"{bound_text(goal, GOAL_LIMIT)}"'


__all__ = [
    "GOAL_LIMIT",
    "ExpectedFailure",
    "bound_text",
    "build_syscall_error",
    "expected_failure_sentence",
    "expected_syscall_error",
    "quoted_goal",
]
