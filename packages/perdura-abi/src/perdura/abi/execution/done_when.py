"""Bounded CEL wait conditions and the WorkItem declaration-site enum.

``done_when`` is a natural-language Claim (see ``perdura.abi.execution.work_claim``),
not a Python check script or a Python expression predicate; no live declaration or
evaluation path runs one. This module keeps the CEL machinery
``WorkItemHandle.wait``'s ``condition`` parameter uses, and ``DoneWhenDeclaration``,
which names which operation declares or revises a Claim.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum, unique
from typing import TYPE_CHECKING

from perdura.abi.json import validate_json_value
from pydantic import BaseModel, ConfigDict, field_validator
from returns.result import Failure, Result, Success

if TYPE_CHECKING:
    from celpy import Environment, Expression

MAX_CONDITION_UTF8_BYTES = 4096
MAX_CONDITION_AST_NODES = 512
MAX_CONDITION_AST_DEPTH = 64
_SINGLE_BINDING_MACROS = frozenset(
    {
        "all",
        "exists",
        "exists_one",
        "filter",
        "map",
    }
)

_MESSAGE_BINDING = "message"
_MESSAGE_MEMBERS = ("meta", "gist")
_TRANSPARENT_RULES = frozenset(
    {
        "expr",
        "conditionalor",
        "conditionaland",
        "relation",
        "addition",
        "multiplication",
        "unary",
        "member",
        "primary",
    }
)

MESSAGE_CONDITION_CONTRACT = (
    "a CEL Boolean expression that reads the mailbox item's meta and gist "
    "through message"
)


@unique
class DoneWhenDeclaration(StrEnum):
    """Agent-visible operation that declares or revises a done_when claim."""

    WORK_CREATE = "work.create"
    WORK_UPDATE = "WorkItemHandle.update"


@unique
class ConditionRejection(StrEnum):
    """Why a CEL condition cannot be declared or evaluated."""

    EMPTY = "empty"
    TOO_LARGE = "too_large"
    TOO_COMPLEX = "too_complex"
    INVALID_SYNTAX = "invalid_syntax"
    CONSTANT_EXPRESSION = "constant_expression"
    REQUIRED_NAME_MISSING = "required_name_missing"
    BINDING_INVALID = "binding_invalid"
    EVALUATION_FAILED = "evaluation_failed"
    NON_BOOLEAN_RESULT = "non_boolean_result"


@dataclass(frozen=True)
class CelConditionFailure:
    """One normalized CEL-library boundary failure."""

    reason: ConditionRejection
    detail: str


@dataclass(frozen=True)
class _CompiledCondition:
    expression: Expression
    referenced_names: tuple[str, ...]


class CelCondition(BaseModel):
    """One immutable, bounded CEL expression persisted by its owning contract."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    expression: str

    @field_validator("expression")
    @classmethod
    def _validate_expression(cls, value: str) -> str:
        expression = value.strip()
        parsed = _compile_condition(expression)
        if isinstance(parsed, Failure):
            failure = parsed.failure()
            raise ValueError(
                "CelCondition.expression: invalid CEL condition; "
                f"reason={failure.reason.value} expression={expression!r} "
                f"detail={failure.detail}"
            )
        return expression


class MessageConditionValidationError(ValueError):
    """The declaration is not a canonical-Message-dependent CEL expression."""

    def __init__(
        self,
        *,
        expression: str,
        rejection: ConditionRejection,
        detail: str,
    ) -> None:
        self.expression = expression
        self.rejection = rejection
        self.detail = detail
        super().__init__(
            "WorkItemHandle.wait rejected this condition declaration: "
            f"{detail}; reason={rejection.value} expression={expression!r} "
            f"expected={MESSAGE_CONDITION_CONTRACT}"
        )


def normalize_done_when(value: CelCondition | str | None) -> str:
    """Render one optional CEL condition as its public expression text."""

    if value is None:
        return ""
    if isinstance(value, CelCondition):
        return value.expression
    return value.strip()


def referenced_names(condition: CelCondition | str) -> tuple[str, ...]:
    """Return referenced top-level CEL bindings in source order."""

    expression = (
        condition.expression if isinstance(condition, CelCondition) else condition
    )
    parsed = _compile_condition(expression)
    if isinstance(parsed, Failure):
        return ()
    return parsed.unwrap().referenced_names


def validate_message_condition(value: str | None) -> CelCondition | None:
    """Construct one CEL condition that explicitly reads ``message``."""

    expression = normalize_done_when(value)
    if not expression:
        return None
    try:
        condition = CelCondition(expression=expression)
    except ValueError as error:
        failure = _condition_failure(expression)
        raise MessageConditionValidationError(
            expression=expression,
            rejection=failure.reason,
            detail=failure.detail,
        ) from error
    if "message" not in referenced_names(condition):
        raise MessageConditionValidationError(
            expression=expression,
            rejection=ConditionRejection.CONSTANT_EXPRESSION,
            detail="it does not read the message binding",
        )
    unknown_member = _unknown_message_member(expression)
    if unknown_member is not None:
        raise MessageConditionValidationError(
            expression=expression,
            rejection=ConditionRejection.BINDING_INVALID,
            detail=(
                f"message has {_MESSAGE_MEMBERS[0]} and {_MESSAGE_MEMBERS[1]}; "
                f"this expression reads message member {unknown_member!r}"
            ),
        )
    return condition


def evaluate_condition(
    condition: CelCondition,
    bindings: Mapping[str, object],
) -> Result[bool, CelConditionFailure]:
    """Evaluate one condition against exact referenced JSON-compatible bindings."""
    from celpy import celtypes, json_to_cel

    parsed = _compile_condition(condition.expression)
    if isinstance(parsed, Failure):
        return Failure(parsed.failure())
    compiled = parsed.unwrap()
    activation: dict[str, celtypes.Value] = {}
    for name in compiled.referenced_names:
        if name not in bindings:
            return Failure(
                CelConditionFailure(
                    reason=ConditionRejection.BINDING_INVALID,
                    detail=f"referenced binding is absent; name={name!r}",
                )
            )
        try:
            json_value = validate_json_value(
                bindings[name],
                location=f"CEL binding {name!r}",
            )
        except ValueError as error:
            return Failure(
                CelConditionFailure(
                    reason=ConditionRejection.BINDING_INVALID,
                    detail=f"name={name!r} error={error}",
                )
            )
        # Type-boundary rationale: cel-python accepts runtime JSON containers whose
        # recursive element type is not exported precisely by its public annotation.
        activation[name] = json_to_cel(json_value)
    try:
        result = _cel_environment().program(compiled.expression).evaluate(activation)
    except Exception as error:
        return Failure(
            CelConditionFailure(
                reason=ConditionRejection.EVALUATION_FAILED,
                detail=f"error_type={type(error).__name__} error={error}",
            )
        )
    if not isinstance(result, celtypes.BoolType):
        return Failure(
            CelConditionFailure(
                reason=ConditionRejection.NON_BOOLEAN_RESULT,
                detail=f"result_type={type(result).__name__}",
            )
        )
    return Success(bool(result))


class _ThreadCelEnvironment(threading.local):
    """Each thread's cel-python Environment, built on that thread's first use."""

    environment: Environment | None = None


_THREAD_CEL_ENVIRONMENT = _ThreadCelEnvironment()
# Serializes every save-construct-restore of the recursion limit: two threads
# constructing at once would otherwise let one save the other's 2500 as its
# caller's limit and restore that.
_CEL_ENVIRONMENT_CONSTRUCTION = threading.Lock()


def _cel_environment() -> Environment:
    """This thread's cel-python Environment, restoring the caller's limit.

    cel-python's Environment constructor rewrites the process-global recursion
    limit to 2500 and never restores it. One instance per thread, not per
    process: ``Environment.program`` and ``CELParser.parse`` pass their
    argument through an instance attribute, so an instance shared across
    threads can evaluate another thread's expression.
    """
    from celpy import Environment

    environment = _THREAD_CEL_ENVIRONMENT.environment
    if environment is None:
        with _CEL_ENVIRONMENT_CONSTRUCTION:
            caller_recursion_limit = sys.getrecursionlimit()
            try:
                environment = Environment()
            finally:
                sys.setrecursionlimit(caller_recursion_limit)
        _THREAD_CEL_ENVIRONMENT.environment = environment
    return environment


def _compile_condition(
    expression: str,
) -> Result[_CompiledCondition, CelConditionFailure]:
    if not expression:
        return Failure(
            CelConditionFailure(
                reason=ConditionRejection.EMPTY,
                detail="expression must not be blank",
            )
        )
    byte_count = len(expression.encode("utf-8"))
    if byte_count > MAX_CONDITION_UTF8_BYTES:
        return Failure(
            CelConditionFailure(
                reason=ConditionRejection.TOO_LARGE,
                detail=(f"utf8_bytes={byte_count} maximum={MAX_CONDITION_UTF8_BYTES}"),
            )
        )
    try:
        compiled = _cel_environment().compile(expression)
    except Exception as error:
        return Failure(
            CelConditionFailure(
                reason=ConditionRejection.INVALID_SYNTAX,
                detail=f"error_type={type(error).__name__} error={error}",
            )
        )
    node_count = sum(1 for _node in compiled.iter_subtrees())
    depth = _expression_depth(compiled)
    if node_count > MAX_CONDITION_AST_NODES or depth > MAX_CONDITION_AST_DEPTH:
        return Failure(
            CelConditionFailure(
                reason=ConditionRejection.TOO_COMPLEX,
                detail=(
                    f"ast_nodes={node_count} maximum_nodes={MAX_CONDITION_AST_NODES} "
                    f"ast_depth={depth} maximum_depth={MAX_CONDITION_AST_DEPTH}"
                ),
            )
        )
    names = tuple(dict.fromkeys(_free_identifiers(compiled, frozenset())))
    return Success(_CompiledCondition(expression=compiled, referenced_names=names))


def _expression_depth(expression: Expression) -> int:
    """The parsed tree's depth, walked with an explicit stack.

    It runs before the depth bound is known to hold, so it must not recurse
    once per level: a bounded expression can parse to thousands of levels.
    """
    from celpy import Expression

    deepest = 0
    pending: list[tuple[Expression, int]] = [(expression, 1)]
    while pending:
        node, depth = pending.pop()
        deepest = max(deepest, depth)
        pending.extend(
            (child, depth + 1)
            for child in node.children
            if isinstance(child, Expression)
        )
    return deepest


def _free_identifiers(
    expression: Expression,
    bound_names: frozenset[str],
) -> tuple[str, ...]:
    """Return source-ordered CEL identifiers not bound by a local macro."""

    if expression.data == "ident" and expression.children:
        name = str(expression.children[0])
        return () if name in bound_names else (name,)
    names: list[str] = []
    for child, scope in _scoped_children(expression, bound_names):
        names.extend(_free_identifiers(child, scope))
    return tuple(names)


def _scoped_children(
    expression: Expression,
    bound_names: frozenset[str],
) -> tuple[tuple[Expression, frozenset[str]], ...]:
    """Return each child expression with the names bound where it is evaluated."""
    from celpy import Expression

    if expression.data == "member_dot_arg":
        macro_children = _macro_scoped_children(expression, bound_names)
        if macro_children is not None:
            return macro_children
    return tuple(
        (child, bound_names)
        for child in expression.children
        if isinstance(child, Expression)
    )


def _macro_scoped_children(
    expression: Expression,
    bound_names: frozenset[str],
) -> tuple[tuple[Expression, frozenset[str]], ...] | None:
    from celpy import Expression

    if len(expression.children) != 3:
        return None
    receiver, method_token, raw_arguments = expression.children
    if not isinstance(receiver, Expression) or not isinstance(
        raw_arguments,
        Expression,
    ):
        return None
    method = str(method_token)
    arguments = tuple(
        child for child in raw_arguments.children if isinstance(child, Expression)
    )
    if method in _SINGLE_BINDING_MACROS and len(arguments) == 2:
        binding = _macro_binding(arguments[0])
        if binding is None:
            return None
        return (
            (receiver, bound_names),
            (arguments[1], bound_names | frozenset({binding})),
        )
    if method == "reduce" and len(arguments) == 4:
        accumulator = _macro_binding(arguments[0])
        item = _macro_binding(arguments[1])
        if accumulator is None or item is None:
            return None
        return (
            (receiver, bound_names),
            (arguments[2], bound_names),
            (arguments[3], bound_names | frozenset({accumulator, item})),
        )
    return None


def _macro_binding(expression: Expression) -> str | None:
    identifiers = tuple(expression.find_data("ident"))
    if len(identifiers) != 1 or not identifiers[0].children:
        return None
    return str(identifiers[0].children[0])


def _unknown_message_member(expression: str) -> str | None:
    """Return the first direct member of ``message`` that is not ``meta``/``gist``.

    Only the member read straight off ``message`` is judged: what lies under
    ``gist`` depends on which Message arrives, so a deeper path is never
    checked. A member that is not statically a string is not judged either.
    """

    parsed = _compile_condition(expression)
    if isinstance(parsed, Failure):
        return None
    for member in _direct_message_members(parsed.unwrap().expression, frozenset()):
        if member not in _MESSAGE_MEMBERS:
            return member
    return None


def _direct_message_members(
    expression: Expression,
    bound_names: frozenset[str],
) -> tuple[str, ...]:
    """Return source-ordered members read directly off the free ``message``."""
    from celpy import Expression

    members: list[str] = []
    children = tuple(
        child for child in expression.children if isinstance(child, Expression)
    )
    if expression.data == "member_dot" and len(expression.children) == 2:
        receiver, name = expression.children
        if isinstance(receiver, Expression) and _is_message(receiver, bound_names):
            members.append(str(name))
    elif expression.data == "member_index" and len(children) == 2:
        receiver, index = children
        if _is_message(receiver, bound_names):
            member = _static_string(index, bound_names)
            if member is not None:
                members.append(member)
    elif (
        expression.data == "relation"
        and len(children) == 2
        and children[0].data == "relation_in"
        and children[0].children
        and isinstance(children[0].children[0], Expression)
        and _is_message(children[1], bound_names)
    ):
        member = _static_string(children[0].children[0], bound_names)
        if member is not None:
            members.append(member)
    for child, scope in _scoped_children(expression, bound_names):
        members.extend(_direct_message_members(child, scope))
    return tuple(members)


def _is_message(expression: Expression, bound_names: frozenset[str]) -> bool:
    """Whether ``expression`` is exactly the free ``message`` identifier."""
    from celpy import Expression

    node = expression
    while node.data in _TRANSPARENT_RULES and len(node.children) == 1:
        child = node.children[0]
        if not isinstance(child, Expression):
            return False
        node = child
    return (
        node.data == "ident"
        and len(node.children) == 1
        and str(node.children[0]) == _MESSAGE_BINDING
        and _MESSAGE_BINDING not in bound_names
    )


def _static_string(expression: Expression, bound_names: frozenset[str]) -> str | None:
    """Return the string ``expression`` always evaluates to, or None if unknown."""

    if _free_identifiers(expression, bound_names):
        return None
    try:
        value = _cel_environment().program(expression).evaluate({})
    except Exception:
        return None
    return value if isinstance(value, str) else None


def _condition_failure(expression: str) -> CelConditionFailure:
    parsed = _compile_condition(expression)
    if isinstance(parsed, Failure):
        return parsed.failure()
    return CelConditionFailure(
        reason=ConditionRejection.INVALID_SYNTAX,
        detail="condition model rejected a compiled expression",
    )


__all__ = [
    "MAX_CONDITION_AST_DEPTH",
    "MAX_CONDITION_AST_NODES",
    "MAX_CONDITION_UTF8_BYTES",
    "MESSAGE_CONDITION_CONTRACT",
    "CelCondition",
    "CelConditionFailure",
    "ConditionRejection",
    "DoneWhenDeclaration",
    "MessageConditionValidationError",
    "evaluate_condition",
    "normalize_done_when",
    "referenced_names",
    "validate_message_condition",
]
