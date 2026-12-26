"""The one renderer of a tool failure that states no sentence of its own.

Two kinds of failure reach an Agent without a domain sentence. A refused
argument -- a Host provider's argument model or the sandbox's binding to the
callable rejected what the Agent passed -- is stated in the tool's own terms:
the tool by the name `man()` resolves, the public parameter, the type its
signature declares and the type that was given, or the limit it passed and by
what length, never the value. Anything else
is stated as `<tool> failed: <clause>. See man('<tool>').`, where the clause
follows the exception's kind. Each sentence is assigned where its error is
built; the developer text stays on the error's `developer` diagnostic and
details, and no internal model, class, module, file or identifier reaches the
Agent from here. `agent_error_text` is the one function every Agent-visible
path states an error through.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum, unique
from functools import lru_cache
from typing import Protocol

from perdura.primitive.text import clip_cell
from pydantic import BaseModel, JsonValue, ValidationError
from pydantic_core import ErrorDetails

TOOL_ARGUMENT_INVALID = "tool_argument_invalid"
"""The `SyscallError.code` of a refused tool argument."""


@unique
class ArgumentProblem(StrEnum):
    """What was wrong with one argument, in the caller's terms."""

    WRONG_TYPE = "wrong_type"
    OUT_OF_BOUNDS = "out_of_bounds"
    WRONG_VALUE = "wrong_value"
    MISSING = "missing"
    UNEXPECTED = "unexpected"
    TOO_MANY_POSITIONAL = "too_many_positional"
    NOT_ACCEPTED = "not_accepted"


@dataclass(frozen=True)
class ArgumentIssue:
    """One refused argument: the public parameter, if one is named."""

    problem: ArgumentProblem
    parameter: str | None = None
    expected: str | None = None
    given: str | None = None
    # Whether a value inside the argument was refused, not the argument itself.
    inside: bool = False

    def as_json(self) -> dict[str, JsonValue]:
        return {
            "problem": self.problem.value,
            "parameter": self.parameter,
            "expected": self.expected,
            "given": self.given,
            "inside": self.inside,
        }


class ToolArgumentsRefused(ValueError):
    """A provider's argument model refused a call, with the hints it declares.

    A provider raises this through `validate_tool_arguments` when one of its
    parameters has a hint worth stating beside the refusal; any other provider's
    `ValidationError` is rendered the same way without hints.
    """

    def __init__(
        self, error: ValidationError, *, hints: Mapping[str, str] | None = None
    ) -> None:
        super().__init__(str(error))
        self.validation_error = error
        self.hints: dict[str, str] = dict(hints or {})


def validate_tool_arguments[ModelT: BaseModel](
    model: type[ModelT],
    raw: Mapping[str, object],
    *,
    hints: Mapping[str, str],
) -> ModelT:
    """Validate `raw` with `model`, carrying `hints` on a refusal."""

    try:
        return model.model_validate(raw)
    except ValidationError as error:
        raise ToolArgumentsRefused(error, hints=hints) from error


class OperationRefused(ValueError):
    """A kernel operation refused by a domain rule whose reason is constant.

    `agent_sentence` is the plain reason the Agent reads: it names no id, value
    or number, so the failure keeps one signature however often it recurs, and
    it is never developer text. The values that located the refusal go in
    `details`, which reach the developer diagnostic and the Host only. Being an
    expected failure, it states itself instead of the generic clause its
    `ValueError` kind would otherwise map to.
    """

    def __init__(
        self,
        agent_sentence: str,
        *,
        details: Mapping[str, JsonValue] | None = None,
    ) -> None:
        if not agent_sentence.strip() or is_developer_text(agent_sentence):
            raise TypeError("an operation refusal states a plain Agent sentence")
        super().__init__(agent_sentence)
        self.agent_sentence = agent_sentence
        self.details: dict[str, JsonValue] = dict(details or {})


@dataclass(frozen=True)
class SignatureParameter:
    name: str
    annotation: str | None
    required: bool
    keyword_only: bool


@lru_cache(maxsize=1024)
def signature_parameters(signature: str) -> tuple[SignatureParameter, ...] | None:
    """The parameters a public signature text declares, or None if unreadable.

    Accepts every declared form: ``await web.request(method: str, ...) -> X``,
    ``show(...) -> X`` and ``async def spawn(command: list[str], ...) -> X``.
    """

    opening = signature.find("(")
    arrow = signature.rfind("->")
    closing = signature.rfind(")", 0, arrow if arrow > opening else len(signature))
    if opening < 0 or closing <= opening:
        return None
    parameters_text = signature[opening + 1 : closing]
    source = f"def _f({parameters_text}): pass"
    try:
        module = ast.parse(source)
    except SyntaxError:
        return None
    function = module.body[0]
    if not isinstance(function, ast.FunctionDef):
        return None
    arguments = function.args

    def annotation(node: ast.arg) -> str | None:
        if node.annotation is None:
            return None
        return ast.get_source_segment(source, node.annotation)

    positional = [*arguments.posonlyargs, *arguments.args]
    first_default = len(positional) - len(arguments.defaults)
    declared = [
        SignatureParameter(
            name=node.arg,
            annotation=annotation(node),
            required=index < first_default,
            keyword_only=False,
        )
        for index, node in enumerate(positional)
    ]
    declared.extend(
        SignatureParameter(
            name=node.arg,
            annotation=annotation(node),
            required=default is None,
            keyword_only=True,
        )
        for node, default in zip(
            arguments.kwonlyargs, arguments.kw_defaults, strict=True
        )
    )
    return tuple(declared)


def _public_parameter(
    name: object, declared: tuple[SignatureParameter, ...] | None
) -> SignatureParameter | None:
    if declared is None or not isinstance(name, str):
        return None
    return next((parameter for parameter in declared if parameter.name == name), None)


def _given_type(value: object) -> str:
    return type(value).__name__


def _counted(count: object, unit: str) -> str:
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def _limit_passed(detail: ErrorDetails) -> tuple[str, str | None] | None:
    """The limit a value of the right type passed, and its length if it has one."""

    limits, value = detail.get("ctx", {}), detail.get("input")
    match detail["type"]:
        case "string_too_long" | "bytes_too_long":
            unit = "character" if detail["type"] == "string_too_long" else "byte"
            return (
                f"at most {_counted(limits['max_length'], unit)}",
                str(len(value)) if isinstance(value, str | bytes) else None,
            )
        case "string_too_short" | "bytes_too_short":
            # Its length may be counted without the spaces around it.
            unit = "character" if detail["type"] == "string_too_short" else "byte"
            return f"at least {_counted(limits['min_length'], unit)}", None
        case "too_long":
            given = limits.get("actual_length")
            return (
                f"at most {_counted(limits['max_length'], 'item')}",
                None if given is None else str(given),
            )
        case "too_short":
            return f"at least {_counted(limits['min_length'], 'item')}", None
        case "greater_than":
            return f"more than {limits['gt']}", None
        case "greater_than_equal":
            return f"at least {limits['ge']}", None
        case "less_than":
            return f"less than {limits['lt']}", None
        case "less_than_equal":
            return f"at most {limits['le']}", None
        case _:
            return None


def _refused_value(
    detail: ErrorDetails, parameter: SignatureParameter
) -> ArgumentIssue:
    # Beside the places inside a value, a location names the types of a union.
    inside = any(isinstance(part, int) for part in detail["loc"][1:])
    if (limit := _limit_passed(detail)) is not None:
        expected, length = limit
        return ArgumentIssue(
            problem=ArgumentProblem.OUT_OF_BOUNDS,
            parameter=parameter.name,
            expected=expected,
            given=length,
            inside=inside,
        )
    given = _given_type(detail.get("input"))
    declared = parameter.annotation or ""
    if not inside:
        # Only the outermost types: the str in list[str] is not one it takes.
        declared = re.sub(r"\[.*?\](?=\s*(\||$))", "", declared)
    if given in re.findall(r"\w+", declared):
        # "must be str, got str" would name nothing to change.
        return ArgumentIssue(
            problem=ArgumentProblem.WRONG_VALUE,
            parameter=parameter.name,
            inside=inside,
        )
    return ArgumentIssue(
        problem=ArgumentProblem.WRONG_TYPE,
        parameter=parameter.name,
        expected=parameter.annotation,
        given=given,
    )


def validation_issues(
    error: ValidationError, signature: str | None
) -> tuple[ArgumentIssue, ...]:
    """The refused arguments a `ValidationError` names, in public terms only.

    A location whose first part is not a public parameter -- an internal field
    such as an invocation id -- names no parameter, so nothing internal leaks.
    """

    declared = None if signature is None else signature_parameters(signature)
    issues: list[ArgumentIssue] = []
    for detail in error.errors(include_url=False):
        location = detail.get("loc", ())
        parameter = _public_parameter(location[0] if location else None, declared)
        if detail.get("type") == "missing":
            issue = ArgumentIssue(
                problem=ArgumentProblem.MISSING,
                parameter=parameter.name if parameter is not None else None,
                expected=parameter.annotation if parameter is not None else None,
            )
        elif parameter is None:
            issue = ArgumentIssue(problem=ArgumentProblem.NOT_ACCEPTED)
        else:
            issue = _refused_value(detail, parameter)
        if issue not in issues:
            issues.append(issue)
    # The other types of a union refuse a value that only passed a limit.
    bounded = {
        issue.parameter
        for issue in issues
        if issue.problem is ArgumentProblem.OUT_OF_BOUNDS
    }
    return tuple(
        issue
        for issue in issues
        if issue.problem is ArgumentProblem.OUT_OF_BOUNDS
        or issue.parameter not in bounded
    )


def binding_issues(
    signature: str, args: Sequence[object], kwargs: Mapping[str, object]
) -> tuple[ArgumentIssue, ...] | None:
    """Why `args`/`kwargs` do not bind to the public signature, or None if they do.

    None also when the signature text cannot be read; the caller then keeps
    its own refusal.
    """

    declared = signature_parameters(signature)
    if declared is None:
        return None
    positional = [parameter for parameter in declared if not parameter.keyword_only]
    names = {parameter.name: parameter for parameter in declared}
    issues: list[ArgumentIssue] = []
    if len(args) > len(positional):
        issues.append(ArgumentIssue(problem=ArgumentProblem.TOO_MANY_POSITIONAL))
    bound = {parameter.name for parameter in positional[: len(args)]}
    for name in kwargs:
        parameter = names.get(name)
        if parameter is None:
            issues.append(
                ArgumentIssue(problem=ArgumentProblem.UNEXPECTED, parameter=name)
            )
        elif name in bound:
            issues.append(
                ArgumentIssue(
                    problem=ArgumentProblem.UNEXPECTED,
                    parameter=name,
                    expected=parameter.annotation,
                )
            )
        else:
            bound.add(name)
    issues.extend(
        ArgumentIssue(
            problem=ArgumentProblem.MISSING,
            parameter=parameter.name,
            expected=parameter.annotation,
        )
        for parameter in declared
        if parameter.required and parameter.name not in bound
    )
    return tuple(issues) or None


def _issue_clause(issue: ArgumentIssue) -> str:
    named = f"a value in {issue.parameter}" if issue.inside else issue.parameter
    match issue.problem:
        case ArgumentProblem.WRONG_VALUE:
            refused = "a value in it" if issue.inside else "this value"
            return f"{issue.parameter} does not accept {refused}"
        case ArgumentProblem.WRONG_TYPE | ArgumentProblem.OUT_OF_BOUNDS:
            expected = (
                f" must be {issue.expected}"
                if issue.expected
                else " has the wrong type"
            )
            given = f", got {issue.given}" if issue.given else ""
            return f"{named}{expected}{given}"
        case ArgumentProblem.MISSING:
            if issue.parameter is None:
                return "a required argument is missing"
            expected = f" ({issue.expected})" if issue.expected else ""
            return f"{issue.parameter}{expected} is required"
        case ArgumentProblem.UNEXPECTED:
            return f"it takes no argument {issue.parameter}"
        case ArgumentProblem.TOO_MANY_POSITIONAL:
            return "it was given more positional arguments than it takes"
        case ArgumentProblem.NOT_ACCEPTED:
            return "its arguments do not match its signature"


def argument_refusal_sentence(
    tool: str | None,
    issues: Sequence[ArgumentIssue],
    *,
    hints: Mapping[str, str] | None = None,
) -> str:
    """One sentence for a refused call, naming each refused public parameter."""

    named = tool or "This call"
    clauses = [_issue_clause(issue) for issue in issues] or [
        _issue_clause(ArgumentIssue(problem=ArgumentProblem.NOT_ACCEPTED))
    ]
    stated_hints = [
        hints[issue.parameter]
        for issue in issues
        if hints and issue.parameter is not None and issue.parameter in hints
    ]
    sentence = f"{named}: {'; '.join(clauses)}; nothing ran."
    if stated_hints:
        sentence = f"{sentence} {' '.join(dict.fromkeys(stated_hints))}"
    return f"{sentence}{_man_pointer(tool)}"


def argument_refusal_details(
    tool: str | None,
    issues: Sequence[ArgumentIssue],
    *,
    hints: Mapping[str, str] | None = None,
) -> dict[str, JsonValue]:
    stated = {
        issue.parameter: hints[issue.parameter]
        for issue in issues
        if hints and issue.parameter is not None and issue.parameter in hints
    }
    return {
        "tool_name": tool,
        "issues": [issue.as_json() for issue in issues],
        "hints": dict(stated),
    }


@unique
class FailureClause(StrEnum):
    """The generic clause a failure without its own sentence is stated with."""

    ARGUMENTS = "it did not accept its arguments"
    NOT_FOUND = "what it names does not exist"
    REFUSED = "it was refused"
    TIMED_OUT = "it did not finish in time"
    DID_NOT_COMPLETE = "it did not complete"


def failure_clause(error: BaseException) -> FailureClause:
    """The clause an exception's kind states, never its text."""

    if isinstance(error, FileNotFoundError | LookupError):
        return FailureClause.NOT_FOUND
    if isinstance(error, PermissionError):
        return FailureClause.REFUSED
    if isinstance(error, TimeoutError):
        return FailureClause.TIMED_OUT
    if isinstance(error, ValueError | TypeError):
        return FailureClause.ARGUMENTS
    return FailureClause.DID_NOT_COMPLETE


def exception_text(error: BaseException, *, named: bool = False) -> str:
    """An exception's own words, or its kind when it has none.

    `named` puts the kind before the words as well.
    """

    kind, words = type(error).__name__, str(error).strip()
    if not words:
        return f"{failure_clause(error).value} ({kind})"
    return f"{kind}: {words}" if named else words


def generic_failure_sentence(
    tool: str | None, clause: FailureClause, *, subject: str = "This call"
) -> str:
    """`<tool> failed: <clause>. See man('<tool>').`; `subject` names no tool."""

    sentence = call_outcome_sentence(tool or subject, CallOutcome.FAILED, clause.value)
    return f"{sentence}{_man_pointer(tool)}"


_CALL_LABEL_MAX_ARGUMENTS = 4
_CALL_LABEL_MAX_VALUE = 24


def call_label(tool: str | None, arguments: object = None) -> str | None:
    """`tool(key=value, ...)`: a call named compactly, its arguments bounded.

    The arguments must already be the recorded, masked ones. At most four keys
    show, each value cut to a few characters, so two calls to one tool with
    different arguments read differently and none grows a line.
    """

    if tool is None:
        return None
    if not isinstance(arguments, dict) or not arguments:
        return f"{tool}()"
    shown: list[str] = []
    for key, value in list(arguments.items())[:_CALL_LABEL_MAX_ARGUMENTS]:
        shown.append(f"{key}={clip_cell(repr(value), _CALL_LABEL_MAX_VALUE)}")
    if len(arguments) > _CALL_LABEL_MAX_ARGUMENTS:
        shown.append("…")
    return f"{tool}({', '.join(shown)})"


@unique
class CallOutcome(StrEnum):
    """How a call ended, in the words the Agent reads.

    This is a vocabulary for sentences only. The persisted operation outcomes,
    error codes and error categories keep their own names; a call that
    succeeded states no sentence because its result is the answer.
    """

    FAILED = "failed"
    REFUSED = "refused"
    CANCELLED = "cancelled"
    NOT_STARTED = "not started"
    AWAITING_APPROVAL = "awaiting approval"
    OUTCOME_UNKNOWN = "outcome unknown"


def handle_call_label(handle_type: str, method: str) -> str:
    """`HandleType.method`: the call named where no tool name is known."""

    return f"{handle_type}.{method}"


def call_outcome_sentence(
    call: str, outcome: CallOutcome, cause: str | None = None
) -> str:
    """The one sentence every ending of a call states: label, outcome, cause.

    `call` is a `call_label` or `handle_call_label`; its arguments are already
    masked. The sentence states facts and decides nothing for the Agent.
    """

    reason = " ".join(cause.split()).rstrip(".") if cause else ""
    if outcome is CallOutcome.AWAITING_APPROVAL:
        return (
            f"{call} did not run: its Step ended while it waited for approval. "
            "The request is still pending."
        )
    head, default = {
        CallOutcome.FAILED: ("failed", FailureClause.DID_NOT_COMPLETE.value),
        CallOutcome.REFUSED: ("was refused", FailureClause.REFUSED.value),
        CallOutcome.CANCELLED: ("was cancelled", ""),
        CallOutcome.NOT_STARTED: ("did not run, so it had no effect", ""),
        CallOutcome.OUTCOME_UNKNOWN: (
            "may or may not have taken effect",
            "no result was recorded",
        ),
    }[outcome]
    reason = reason or default
    # A cause that is a full sentence stays its own sentence after the outcome;
    # a clause follows it after a colon.
    if not reason:
        sentence = f"{call} {head}."
    elif reason[0].isupper():
        sentence = f"{call} {head}. {reason}."
    else:
        sentence = f"{call} {head}: {reason}."
    if outcome is CallOutcome.OUTCOME_UNKNOWN:
        return f"{sentence} If it did happen, a retry does it twice."
    return sentence


def outcome_unknown_sentence(
    tool: str | None,
    arguments: object = None,
    *,
    cause: str | None = None,
    subject: str = "The call",
) -> str:
    """What an Agent is told about an effect that may or may not have happened.

    `arguments` are the call's masked arguments; they tell two calls to one
    tool apart and belong to this sentence only, never to a signature.
    """

    return call_outcome_sentence(
        call_label(tool, arguments) or subject, CallOutcome.OUTCOME_UNKNOWN, cause
    )


def call_failure_sentence(
    call: str,
    text: str,
    clause: FailureClause = FailureClause.DID_NOT_COMPLETE,
) -> str:
    """`<call> failed: <text>.`, or the generic clause when `text` is not plain.

    For a failure whose producer holds a call label and the failure's text.
    """

    plain = " ".join(text.split())
    cause = clause.value if not plain or is_developer_text(plain) else plain
    return call_outcome_sentence(call, CallOutcome.FAILED, cause)


def exception_failure_sentence(
    tool: str | None, error: BaseException, *, subject: str = "This call"
) -> str:
    """The sentence for an exception that words no sentence of its own.

    Called once, where the failure's error is built. A provider's own plain
    text, such as Playwright's error text the browser surface forwards, is the
    sentence; text that carries developer-log markers is not, and the generic
    sentence for the exception's kind is stated instead.
    """

    return stated_text_sentence(
        tool, str(error), failure_clause(error), subject=subject
    )


def stated_text_sentence(
    tool: str | None, text: str, clause: FailureClause, *, subject: str = "This call"
) -> str:
    """`text` as the sentence when it is plain, else the generic sentence.

    For a failure whose producer holds only text, such as a sandbox report,
    stated once where its error is built.
    """

    plain = " ".join(text.split())
    if plain and not is_developer_text(plain):
        return plain
    return generic_failure_sentence(tool, clause, subject=subject)


class AgentStatedError(Protocol):
    """The fields of an error that every Agent-visible path may read."""

    @property
    def agent_sentence(self) -> str: ...

    @property
    def expected(self) -> bool: ...


def agent_error_text(error: AgentStatedError, *, stated_by_row: bool) -> str | None:
    """What every Agent-visible path states for one error.

    None when a tool result row already states this expected failure, which
    it then states exactly once; otherwise the error's agent sentence.
    Nothing here can read developer text: the protocol exposes none.
    """

    if stated_by_row and error.expected:
        return None
    return error.agent_sentence


def _man_pointer(tool: str | None) -> str:
    return f" See man({tool!r})." if tool else ""


_DEVELOPER_MARKERS = (
    # A file location prefix: "memory_driver.py:read: ...".
    re.compile(r"\b[\w/]+\.py\b"),
    # A bracketed module location: "[syscall_bus._recorded_outcome] ...".
    re.compile(r"\[[a-z_][\w]*(?:\.[\w]+)+\]"),
    # A dotted module or function location prefix: "abi.temporal.admit: ...".
    re.compile(r"^(?:[a-z_]\w*\.){2,}[a-z_]\w*:"),
    # A bound Python callable: "WebRequestTool.__call__()".
    re.compile(r"\b\w+\.__\w+__\b"),
    # A diagnostic tail: "actual='x'", "value_type=...", "operation_id=...".
    re.compile(r"\b[a-z_]+(?:_id|_ids|_type|_types|actual|value|args)=\S"),
    # Pydantic's own rendering.
    re.compile(r"validation errors? for \w+"),
    re.compile(r"errors\.pydantic\.dev"),
)


def is_developer_text(text: str) -> bool:
    """Whether `text` carries this codebase's developer-log markers.

    Developer messages state a file or function location, a ``key=value``
    diagnostic tail or a model name; an Agent sentence states none of them.
    """

    return any(marker.search(text) for marker in _DEVELOPER_MARKERS)


__all__ = [
    "TOOL_ARGUMENT_INVALID",
    "AgentStatedError",
    "ArgumentIssue",
    "ArgumentProblem",
    "CallOutcome",
    "FailureClause",
    "OperationRefused",
    "SignatureParameter",
    "ToolArgumentsRefused",
    "agent_error_text",
    "argument_refusal_details",
    "argument_refusal_sentence",
    "binding_issues",
    "call_failure_sentence",
    "call_label",
    "call_outcome_sentence",
    "exception_failure_sentence",
    "exception_text",
    "failure_clause",
    "generic_failure_sentence",
    "handle_call_label",
    "is_developer_text",
    "outcome_unknown_sentence",
    "signature_parameters",
    "stated_text_sentence",
    "validate_tool_arguments",
    "validation_issues",
]
