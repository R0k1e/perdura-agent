"""The names and arguments under which hooks know a call that has moved.

A hook selects a Tool by name and reads its arguments, so the names of a
release are part of the Plugin interface. A Tool that took over the work of a
released one states that here, in its own declaration.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar

from perdura.abi.json import JsonObject, JsonValue
from pydantic import BaseModel, ConfigDict, Field


class ReleasedCall(BaseModel):
    """One released name of a call, and what its arguments were called there."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    when: Mapping[str, bool] = Field(default_factory=dict)
    """The Handle's identity fields that must be set, or empty, for this name."""
    renamed: Mapping[str, str] = Field(default_factory=dict)
    """Each released argument that has another name now, and that name."""
    present_name_was_another_call: bool = False
    """Whether the release had other calls under the name this one has now. A hook
    on that name keeps to those."""
    without: Mapping[str, JsonValue] = Field(default_factory=dict)
    """Each released argument this call has no counterpart of, and the value it
    had in a call that did not use it."""

    def applies(self, identity: Mapping[str, object]) -> bool:
        return all(bool(identity.get(name)) is set_ for name, set_ in self.when.items())

    def arguments(self, given: JsonObject) -> JsonObject:
        return {
            **self.without,
            **given,
            **{name: given.get(present) for name, present in self.renamed.items()},
        }


_RELEASED_NAMES: ContextVar[tuple[str, ...]] = ContextVar(
    "perdura_released_names", default=()
)


@contextmanager
def released_names_scope(names: tuple[str, ...]) -> Iterator[None]:
    """State the released names of the one call made inside this scope."""

    token = _RELEASED_NAMES.set(names)
    try:
        yield
    finally:
        _RELEASED_NAMES.reset(token)


def current_released_names() -> tuple[str, ...]:
    return _RELEASED_NAMES.get()


def released_result_read(visible_prefix: str) -> str:
    """The released name of reading a Handle's result, which ``await`` does now."""

    return f"{visible_prefix}.get"


__all__ = [
    "ReleasedCall",
    "current_released_names",
    "released_names_scope",
    "released_result_read",
]
