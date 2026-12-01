"""A locator is the recorded chain of the Agent's own Playwright calls.

A Playwright `Locator` cannot leave the Host process or survive a sandbox
restore, so the sandbox never holds one. What the Agent holds instead is the
calls it made -- `get_by_role(...)`, `nth(...)` -- as data, and the Host replays
them on the real Page or Frame. This module is that data: the wire values a call
argument can be, the chain of steps, and the bounds that keep a chain small.

Two calls that mean the same thing record the same chain, byte for byte: every
argument is stored by its parameter name, sorted, with the ones left at `None`
dropped. That canonical text is the identity of the Handle that holds the chain.
"""

from __future__ import annotations

import json
from enum import StrEnum
from typing import Literal

from perdura.abi.json import JsonObject
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    TypeAdapter,
    model_validator,
)

MAX_CHAIN_STEPS = 8
MAX_STRING_CHARS = 2000
MAX_NESTING = 2
"""How many chains may sit inside the one the Agent is building: `has=` holding a `has=`."""

MAX_VALUE_DEPTH = 6
"""How deep lists and objects may nest inside one argument."""


class WireKind(StrEnum):
    OBJECT = "object"
    REGEX = "regex"
    CHAIN = "chain"


class RegexValue(BaseModel):
    """A `re.Pattern`, sent as its source and flags and rebuilt on the Host."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WireKind.REGEX] = WireKind.REGEX
    pattern: StrictStr
    flags: StrictInt = Field(ge=0)


class WireObject(BaseModel):
    """A dict the Agent passed, tagged so it is never taken for another wire value."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WireKind.OBJECT] = WireKind.OBJECT
    entries: dict[str, WireValue]


class NestedChain(BaseModel):
    """A `LocatorHandle` passed as an argument, of the same page or frame."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WireKind.CHAIN] = WireKind.CHAIN
    steps: tuple[LocatorStep, ...] = Field(min_length=1, max_length=MAX_CHAIN_STEPS)


type WireValue = (
    StrictStr
    | StrictInt
    | StrictFloat
    | StrictBool
    | None
    | list[WireValue]
    | WireObject
    | RegexValue
    | NestedChain
)


class LocatorStep(BaseModel):
    """One `Locator` call the Agent made, by the name Playwright gives it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    method: StrictStr
    kwargs: dict[str, WireValue] = Field(default_factory=dict)


for _model in (WireObject, NestedChain, LocatorStep):
    _model.model_rebuild()


class LocatorChain(BaseModel):
    """Every call that was made to reach one locator, in order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    steps: tuple[LocatorStep, ...] = Field(min_length=1, max_length=MAX_CHAIN_STEPS)

    @model_validator(mode="after")
    def _within_bounds(self) -> LocatorChain:
        _check_steps(self.steps, nesting=0, bound_strings=True)
        return self

    def canonical(self) -> str:
        """The one text every equal chain has: sorted keys, no spaces, no escapes."""
        return json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )


def _check_steps(
    steps: tuple[LocatorStep, ...], *, nesting: int, bound_strings: bool
) -> None:
    if nesting > MAX_NESTING:
        raise ValueError(
            f"a locator argument holds another locator {nesting} levels deep; "
            f"at most {MAX_NESTING} are kept"
        )
    for step in steps:
        for value in step.kwargs.values():
            _check_value(value, nesting=nesting, depth=1, bound_strings=bound_strings)


def _check_value(
    value: WireValue, *, nesting: int, depth: int, bound_strings: bool
) -> None:
    if depth > MAX_VALUE_DEPTH:
        raise ValueError(
            f"an argument nests lists or objects more than {MAX_VALUE_DEPTH} deep"
        )
    if isinstance(value, str):
        if bound_strings and len(value) > MAX_STRING_CHARS:
            raise ValueError(
                f"a locator argument is {len(value)} characters; at most "
                f"{MAX_STRING_CHARS} are kept, so match on a shorter part of it"
            )
    elif isinstance(value, list):
        for item in value:
            _check_value(
                item, nesting=nesting, depth=depth + 1, bound_strings=bound_strings
            )
    elif isinstance(value, WireObject):
        for item in value.entries.values():
            _check_value(
                item, nesting=nesting, depth=depth + 1, bound_strings=bound_strings
            )
    elif isinstance(value, RegexValue):
        if len(value.pattern) > MAX_STRING_CHARS:
            raise ValueError(
                f"a regular expression is {len(value.pattern)} characters; at "
                f"most {MAX_STRING_CHARS} are kept"
            )
    elif isinstance(value, NestedChain):
        _check_steps(value.steps, nesting=nesting + 1, bound_strings=True)


_CHAIN_ADAPTER = TypeAdapter(LocatorChain)
_ARGUMENTS_ADAPTER: TypeAdapter[dict[str, WireValue]] = TypeAdapter(
    dict[str, WireValue]
)


def parse_chain(raw: object) -> LocatorChain:
    """Validate a chain that arrived from the sandbox."""
    return _CHAIN_ADAPTER.validate_python(raw)


def chain_from_canonical(text: str) -> LocatorChain:
    """Read a chain back from the text a Handle keeps as its identity."""
    return _CHAIN_ADAPTER.validate_json(text)


def dump_wire_arguments(arguments: dict[str, WireValue]) -> JsonObject:
    """One call's arguments, as the JSON the kernel operation carries."""
    return _ARGUMENTS_ADAPTER.dump_python(arguments, mode="json")


def parse_wire_arguments(raw: object) -> dict[str, WireValue]:
    """Validate one call's arguments that arrived from the sandbox.

    A string argument is as long as the Agent made it -- `fill` may carry a
    paragraph -- but a locator inside it is bounded like any other chain.
    """
    arguments = _ARGUMENTS_ADAPTER.validate_python(raw)
    for value in arguments.values():
        _check_value(value, nesting=0, depth=1, bound_strings=False)
    return arguments
