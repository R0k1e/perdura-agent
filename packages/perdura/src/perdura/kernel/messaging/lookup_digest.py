"""What the lookups of a kind say of a row, as one digest.

A row keeps its lookup values from when it was written. A build that computes
another value no longer finds the older rows, and nothing on disk disagrees
with it. A reviewed digest shows such a change on the branch that makes it.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from hashlib import sha256
from pathlib import Path
from types import FunctionType


def lookup_digest(lookups: Mapping[str, Callable[..., object]]) -> str:
    """The hex sha256 of the names of these lookups and of what computes them.

    It covers the functions of the product a lookup calls, however deep, and
    neither comments nor layout.
    """

    seen: set[FunctionType] = set()
    text = "\n".join(
        f"{name}\n{part}"
        for name, value_of in sorted(lookups.items())
        for part in _definitions(value_of, seen)
    )
    return sha256(text.encode()).hexdigest()


def _definitions(function: object, seen: set[FunctionType]) -> Iterator[str]:
    if (
        not isinstance(function, FunctionType)
        or function in seen
        or not function.__module__.startswith("perdura.")
    ):
        return
    seen.add(function)
    code = function.__code__
    for node in _nodes(code.co_filename).get(code.co_firstlineno, ()):
        yield ast.dump(node)
        for used in ast.walk(node):
            if isinstance(used, ast.Name):
                yield from _definitions(function.__globals__.get(used.id), seen)


@cache
def _nodes(path: str) -> dict[int, list[ast.AST]]:
    found: dict[int, list[ast.AST]] = {}
    for node in ast.walk(ast.parse(Path(path).read_text(encoding="utf-8"))):
        if isinstance(node, ast.FunctionDef | ast.Lambda):
            found.setdefault(node.lineno, []).append(node)
    return found


__all__ = ["lookup_digest"]
