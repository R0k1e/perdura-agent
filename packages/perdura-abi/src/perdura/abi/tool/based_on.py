"""What one effectful call rests on, named by the code that makes it.

A reference is a file path, a URL, the id of a Runtime object, a Handle of one,
or an entry of ``me.context``. The Host compares each reference's version with
the one that was read before the effect commits.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import PurePath

from perdura.abi.execution.source_version import BASED_ON_LIMIT
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.object_reference import waited_identity
from perdura.primitive.object_identity import is_short_object_id

_REFERENCES: ContextVar[tuple[str, ...]] = ContextVar("perdura_based_on", default=())


def source_references(value: object) -> tuple[str, ...]:
    """The references one ``based_on`` argument names, each once."""

    if value is None:
        return ()
    items = value if isinstance(value, list | tuple | set | frozenset) else (value,)
    references = tuple(dict.fromkeys(_reference(item) for item in items))
    if len(references) > BASED_ON_LIMIT:
        raise ValueError(f"based_on takes at most {BASED_ON_LIMIT} references")
    return references


def _reference(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("id")
    if isinstance(value, BaseHandle):
        return waited_identity(value)
    if isinstance(value, PurePath):
        value = str(value)
    if isinstance(value, str) and value.strip():
        if "://" in value or is_short_object_id(value):
            return value
        return os.path.realpath(os.path.expanduser(value))
    raise TypeError(
        "based_on takes file paths, URLs, object ids, Handles or me.context entries"
    )


@contextmanager
def based_on_scope(references: tuple[str, ...]) -> Iterator[None]:
    """State what the call made inside this scope rests on."""

    if not references:
        # A call made inside another keeps what the outer call rests on.
        yield
        return
    token = _REFERENCES.set(references)
    try:
        yield
    finally:
        _REFERENCES.reset(token)


def current_references() -> tuple[str, ...]:
    return _REFERENCES.get()


__all__ = ["based_on_scope", "current_references", "source_references"]
