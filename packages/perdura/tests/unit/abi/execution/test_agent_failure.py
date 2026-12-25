"""A refused tool argument is stated in the tool's own terms (ARGUMENT-REFUSAL-RENDERED).

The renderer names the tool, the public parameter, the type the signature
declares and the type that was given. It never names the provider's argument
model, an internal field, the refused value or pydantic's own rendering.
"""

from __future__ import annotations

from perdura.abi.execution.agent_failure import (
    ArgumentProblem,
    FailureClause,
    argument_refusal_sentence,
    binding_issues,
    exception_text,
    failure_clause,
    generic_failure_sentence,
    is_developer_text,
    validation_issues,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

_SIGNATURE = (
    "async def spawn(command: list[str], timeout: int | None = 30, "
    "env: dict[str, str] | None = None) -> ShellInvocationHandle"
)


class _PreparedInternalModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(min_length=1)
    command: tuple[str, ...] = Field(min_length=1)
    timeout: int | None = None


def _refusal(**raw: object) -> ValidationError:
    try:
        _PreparedInternalModel.model_validate(raw)
    except ValidationError as error:
        return error
    raise AssertionError("the model accepted a refused argument")


def test_a_wrong_typed_parameter_is_named_with_its_declared_and_given_type() -> None:
    issues = validation_issues(
        _refusal(session_id="s", command="curl -s secret-host"), _SIGNATURE
    )

    assert [(issue.problem, issue.parameter) for issue in issues] == [
        (ArgumentProblem.WRONG_TYPE, "command")
    ]
    assert issues[0].expected == "list[str]"
    assert issues[0].given == "str"
    sentence = argument_refusal_sentence(
        "ShellSessionHandle.spawn", issues, hints={"command": "an argv list"}
    )
    assert "ShellSessionHandle.spawn" in sentence
    assert "man('ShellSessionHandle.spawn')" in sentence
    assert "an argv list" in sentence
    for internal in ("_PreparedInternalModel", "pydantic", "secret-host", "tuple"):
        assert internal not in sentence


def test_an_internal_field_names_no_parameter() -> None:
    issues = validation_issues(_refusal(session_id="", command=["true"]), _SIGNATURE)

    assert [(issue.problem, issue.parameter) for issue in issues] == [
        (ArgumentProblem.NOT_ACCEPTED, None)
    ]
    sentence = argument_refusal_sentence("ShellSessionHandle.spawn", issues)
    assert "session_id" not in sentence
    assert "_PreparedInternalModel" not in sentence


def test_a_call_that_does_not_bind_names_the_missing_and_the_unexpected() -> None:
    signature = "await web.request(method: str, url: str, *, timeout: float = 30) -> X"

    missing = binding_issues(signature, ("https://example.invalid",), {})
    unexpected = binding_issues(signature, ("GET", "https://e.invalid"), {"body": 1})

    assert missing is not None
    assert [(issue.problem, issue.parameter) for issue in missing] == [
        (ArgumentProblem.MISSING, "url")
    ]
    assert unexpected is not None
    assert [(issue.problem, issue.parameter) for issue in unexpected] == [
        (ArgumentProblem.UNEXPECTED, "body")
    ]
    assert binding_issues(signature, ("GET", "https://e.invalid"), {}) is None


def test_the_generic_sentence_names_the_tool_and_the_kind_only() -> None:
    error = ValueError("memory_driver.py:read: refused; actual='x' value_type='str'")

    sentence = generic_failure_sentence("wiki.read", failure_clause(error))

    assert failure_clause(error) is FailureClause.ARGUMENTS
    assert "wiki.read" in sentence
    assert "man('wiki.read')" in sentence
    assert "memory_driver" not in sentence
    assert "actual" not in sentence


def test_developer_text_is_told_apart_from_an_agent_sentence() -> None:
    assert is_developer_text("memory_driver.py:memory.read_entry: no concept")
    assert is_developer_text("[syscall_bus._recorded_outcome] reply missing")
    assert is_developer_text("abi.temporal.admit_duration_seconds: bad timeout")
    assert is_developer_text("WebRequestTool.__call__() missing 1 argument")
    assert is_developer_text("refused; operation_id='op-1'")
    assert is_developer_text("1 validation error for PreparedShellSpawn")
    assert not is_developer_text(
        "show: mime and page apply only to show(path=...) and raw bytes."
    )
    assert not is_developer_text(
        "locator.click: did not finish within its 5000 ms in-Step budget."
    )


def test_an_exception_without_words_is_stated_by_its_kind() -> None:
    assert exception_text(TimeoutError()) == "it did not finish in time (TimeoutError)"
    assert exception_text(OSError(), named=True) == "it did not complete (OSError)"
    assert exception_text(OSError("disk is full")) == "disk is full"
    assert exception_text(OSError("disk is full"), named=True) == (
        "OSError: disk is full"
    )
