"""Mutation identity distinct from transport request tracing."""

from __future__ import annotations

from typing import Annotated, NewType

from pydantic import StringConstraints

_IdempotencyKeyText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
]

IdempotencyKey = NewType("IdempotencyKey", _IdempotencyKeyText)

__all__ = ["IdempotencyKey"]
