"""The text an Agent reads a Context's return contract as.

A return contract is a Python type or a Pydantic ``TypeAdapter``, fixed when
the Context is created. The Agent reads it as ``me.context.returns = <text>``
and a bare-return refusal names the same text, so the text is computed once,
at creation, in the type vocabulary ``[Capabilities]`` signatures use: builtin
names, ``list[str]``, ``A | B``, and a model as ``{"field": type, ...}`` with
``"field"?:`` for an optional field. A recursive JSON alias such as
``JsonValue`` names nothing the Agent can read, so a container of it is
written as its bare container (``list``, ``dict``).
"""

from __future__ import annotations

import types
from collections.abc import Iterable
from typing import (
    Annotated,
    ForwardRef,
    Literal,
    NotRequired,
    Required,
    TypeAliasType,
    TypeGuard,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)

from pydantic import BaseModel, TypeAdapter


def return_contract_excerpt(contract: object) -> str:
    """The Agent-visible text of one return contract."""

    if isinstance(contract, TypeAdapter):
        # The adapter keeps the type it was built from; no public accessor
        # exists for it.
        return _type_text(getattr(contract, "_type", object), frozenset())
    return _type_text(contract, frozenset())


def _type_text(tp: object, seen: frozenset[int]) -> str:
    if tp is None or tp is types.NoneType:
        return "None"
    if tp is object:
        return "object"
    if _is_alias(tp):
        if id(tp) in seen:
            return tp.__name__
        return _type_text(tp.__value__, seen | {id(tp)})
    origin = get_origin(tp)
    arguments = get_args(tp)
    if origin is Annotated or origin is Required or origin is NotRequired:
        return _type_text(arguments[0], seen)
    if origin is Union or origin is types.UnionType:
        return " | ".join(_type_text(argument, seen) for argument in arguments)
    if origin is Literal:
        return f"Literal[{', '.join(repr(argument) for argument in arguments)}]"
    if origin is not None:
        name = getattr(origin, "__name__", str(origin))
        if not arguments or any(
            _is_alias(argument) or isinstance(argument, ForwardRef | str)
            for argument in arguments
        ):
            return name
        rendered = ", ".join(
            "..." if argument is Ellipsis else _type_text(argument, seen)
            for argument in arguments
        )
        return f"{name}[{rendered}]"
    if isinstance(tp, type) and id(tp) in seen:
        return tp.__name__
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        return _fields_text(
            (
                (name, field.annotation, field.is_required())
                for name, field in tp.model_fields.items()
            ),
            seen | {id(tp)},
        )
    if isinstance(tp, type) and is_typeddict(tp):
        required = getattr(tp, "__required_keys__", frozenset())
        return _fields_text(
            (
                (name, annotation, name in required)
                for name, annotation in get_type_hints(tp).items()
            ),
            seen | {id(tp)},
        )
    if isinstance(tp, type):
        return tp.__name__
    # A typing special form such as Any reads by its bare name.
    return str(tp).removeprefix("typing.")


def _is_alias(tp: object) -> TypeGuard[TypeAliasType]:
    # Pydantic declares JsonValue with typing_extensions' own TypeAliasType,
    # which is not the typing class on every Python this runs on.
    return isinstance(tp, TypeAliasType) or type(tp).__name__ == "TypeAliasType"


def _fields_text(
    fields: Iterable[tuple[str, object, bool]],
    seen: frozenset[int],
) -> str:
    rendered = [
        f'"{name}": {_type_text(annotation, seen)}'
        if required
        else f'"{name}"?: {_type_text(annotation, seen)}'
        for name, annotation, required in fields
    ]
    return f"{{{', '.join(rendered)}}}"


__all__ = ["return_contract_excerpt"]
