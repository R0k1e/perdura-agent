"""The one place a ``tool_result`` digest is built.

A callable that declares ``ToolGist.DIGEST`` authors its row's gist with these
functions, so every digest uses one vocabulary: ``chars``, ``lines``,
``items``, ``keys``, ``head`` and ``tail``, beside the callable's own decision
fields under the names its value uses for them. A result that is small stays
itself; ``stays_itself`` is the one statement of that rule and ``gist_of``
the one place it is applied.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence

from perdura.abi.tool.definition import ToolCallOutcome
from perdura.primitive.text import ClipSide, clip_cell

HEAD_CHARS = 200
"""How many leading characters a ``head`` carries."""

TAIL_LINES = 5
"""How many trailing lines a ``tail`` carries."""

TAIL_CHARS = 600
"""The most characters a ``tail`` carries, whatever its lines hold."""

PREVIEW_ITEMS = 5
"""The most elements a list preview carries."""

PREVIEW_KEYS = 20
"""The most keys a ``keys`` list carries."""

SMALL_CHARS = 200
"""A result whose JSON encoding is at most this long is its own gist."""


def encoded_chars(value: object) -> int:
    """The length of a value's JSON encoding; a value with none counts its repr."""

    return len(json.dumps(value, ensure_ascii=False, default=repr))


def stays_itself(value: object) -> bool:
    """Whether a digest callable's result is small enough to be its own gist.

    A number, a boolean and ``None`` always are. Any other value is when its
    JSON encoding is at most ``SMALL_CHARS`` characters.
    """

    if value is None or isinstance(value, bool | int | float):
        return True
    return encoded_chars(value) <= SMALL_CHARS


def gist_of[ValueT](value: ValueT, digest: Callable[[ValueT], object]) -> object:
    """The gist of a digest callable's result: itself when small, else its digest."""

    if stays_itself(value):
        return value
    return digest(value)


def digest_outcome[ValueT](
    value: ValueT, digest: Callable[[ValueT], object]
) -> ToolCallOutcome[ValueT]:
    """What a digest callable returns: the value for the code, its gist for the row.

    The audit receipt is the return value, so a Step's recorded tool call
    still states what the call returned.
    """

    return ToolCallOutcome(
        return_value=value,
        gist=gist_of(value, digest),
        receipt_payload=value,
    )


def cut(text: str, limit: int) -> str:
    """The first ``limit`` characters of a text, marked when longer."""

    return clip_cell(text, limit)


def head(text: str) -> str:
    """The first ``HEAD_CHARS`` characters of a text, marked when longer."""

    return clip_cell(text, HEAD_CHARS)


def tail(text: str) -> str:
    """The last ``TAIL_LINES`` lines of a text, at most ``TAIL_CHARS`` characters."""

    last_lines = "\n".join(text.splitlines()[-TAIL_LINES:])
    return clip_cell(last_lines, TAIL_CHARS, side=ClipSide.END)


def line_count(text: str) -> int:
    """How many lines a text has."""

    return len(text.splitlines())


def text_digest(text: str) -> dict[str, object]:
    """``{chars, lines, head}`` of a text read."""

    return {"chars": len(text), "lines": line_count(text), "head": head(text)}


def tail_digest(text: str) -> dict[str, object]:
    """``{chars, lines, tail}`` of an output stream; no ``tail`` when it is empty."""

    digest: dict[str, object] = {"chars": len(text), "lines": line_count(text)}
    if text:
        digest["tail"] = tail(text)
    return digest


def first_items[ItemT](
    items: Sequence[ItemT], count: int = PREVIEW_ITEMS
) -> list[ItemT]:
    """The first elements of a list, at most ``PREVIEW_ITEMS``."""

    return list(items[: min(count, PREVIEW_ITEMS)])


def last_items[ItemT](
    items: Sequence[ItemT], count: int = PREVIEW_ITEMS
) -> list[ItemT]:
    """The last elements of a list, at most ``PREVIEW_ITEMS``."""

    bound = min(count, PREVIEW_ITEMS)
    if bound <= 0:
        return []
    return list(items[-bound:])


def cut_strings(value: object, limit: int) -> object:
    """A preview element with every string directly inside it cut to ``limit``."""

    if isinstance(value, str):
        return cut(value, limit)
    if isinstance(value, Mapping):
        return {
            str(key): cut(item, limit) if isinstance(item, str) else item
            for key, item in value.items()
        }
    return value


def shape_digest(value: object) -> dict[str, object]:
    """``{type, items or keys, chars, head}`` of a value whose shape the callable does not fix.

    ``chars`` is the length of the JSON encoding and ``head`` its first
    characters, except for a text, whose own length and head they are.
    """

    if isinstance(value, str):
        return {"type": "str", "chars": len(value), "head": head(value)}
    encoded = json.dumps(value, ensure_ascii=False, default=repr)
    digest: dict[str, object] = {"type": type(value).__name__}
    if isinstance(value, Mapping):
        keys = [str(key) for key in value]
        if len(keys) > PREVIEW_KEYS:
            digest["items"] = len(keys)
        digest["keys"] = keys[:PREVIEW_KEYS]
    elif isinstance(value, list | tuple):
        digest["items"] = len(value)
    digest["chars"] = len(encoded)
    digest["head"] = head(encoded)
    return digest


__all__ = [
    "HEAD_CHARS",
    "PREVIEW_ITEMS",
    "PREVIEW_KEYS",
    "SMALL_CHARS",
    "TAIL_CHARS",
    "TAIL_LINES",
    "cut",
    "cut_strings",
    "digest_outcome",
    "encoded_chars",
    "first_items",
    "gist_of",
    "head",
    "last_items",
    "line_count",
    "shape_digest",
    "stays_itself",
    "tail",
    "tail_digest",
    "text_digest",
]
