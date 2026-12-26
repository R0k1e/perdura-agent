"""What a released Agent was called with and has to return, as standing context.

v0.1.4 gave a Context the arguments of the call that created it and the type of
the result it owed, and showed both in every prompt. This build has neither, so
the upgrade tells them once, in the standing context every prompt holds.

The arguments are told whole. Their text in the store is cut after a few hundred
characters, so they are read from their value file. That file is a pickle an
Agent's code wrote: it is read only when it holds nothing but plain data. Where
the file is gone or holds anything else, the Agent is told the text in the store,
and that it may be cut. A file that is there and cannot be read fails the upgrade
of this Context instead, and the next start tries again.
"""

from __future__ import annotations

import io
import pickle
import sqlite3
from pathlib import Path

from perdura.kernel.context.context_sections import (
    ENTRY_TEXT_CHARS,
    ContextEntry,
    context_entry_id,
)
from pydantic import BaseModel, ConfigDict, JsonValue

from .namespace_owner import store_directory
from .stored_records import released_records

_VALUES = "python-values"
_PAYLOAD = "value-graph.cloudpickle"
_NOTHING = frozenset({None, "", "{}"})
# The kind the Agent's own standing entries have.
_KIND = "fact"


class _Shape(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class _Value(_Shape):
    python_value_id: str


class _Signature(_Shape):
    arguments: _Value | None = None
    arguments_excerpt: str | None = None
    return_contract_excerpt: str | None = None
    creator: JsonValue = None


class _Metadata(_Shape):
    goal_signature: _Signature | None = None
    goal_outcome: JsonValue = None


class _PlainData(pickle.Unpickler):
    """Reads numbers, texts and containers, and refuses every other object."""

    def find_class(self, module: str, name: str) -> object:
        raise pickle.UnpicklingError(f"Not plain data: {module}.{name}")


def _arguments(directory: Path | None, signature: _Signature) -> str | None:
    """The sentence that tells the arguments, or None for a call without any."""

    excerpt = signature.arguments_excerpt
    if signature.arguments is None or excerpt in _NOTHING:
        return None
    left = (
        "Of the arguments you were called with, only this text of them is left, "
        f"and it may be cut: {excerpt}"
    )
    if directory is None:
        return left
    file = directory / _VALUES / signature.arguments.python_value_id / _PAYLOAD
    try:
        stored = file.read_bytes()
    except FileNotFoundError:
        return left
    try:
        arguments = _PlainData(io.BytesIO(stored)).load()
    except Exception:
        # A damaged pickle raises whatever its broken bytes lead to.
        return left
    return f"You were called with these arguments: {arguments!r}"


def called_with(connection: sqlite3.Connection, *, version: int) -> ContextEntry | None:
    """The entry that tells them, or None for a Context called with nothing."""

    (stored,) = released_records(connection, "context.metadata")
    metadata = _Metadata.model_validate_json(stored.body)
    signature = metadata.goal_signature
    if signature is None:
        return None
    told = []
    arguments = _arguments(store_directory(connection), signature)
    if arguments is not None:
        told.append(arguments)
    # A person's call names no type: "any JSON value" asks for nothing.
    if signature.creator is not None and metadata.goal_outcome is None:
        returns = signature.return_contract_excerpt
        if returns is not None:
            told.append(
                "The Agent that called you asked for a result of this type: "
                f"{returns}. Complete its WorkItem with one."
            )
    if not told:
        return None
    return ContextEntry(
        id=context_entry_id("seed", "called-with"),
        kind=_KIND,
        text="\n".join(told)[:ENTRY_TEXT_CHARS],
        version=version,
    )


__all__ = ["called_with"]
