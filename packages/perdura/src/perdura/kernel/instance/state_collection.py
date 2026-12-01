"""Immutable collection helpers for instance reducers."""

from __future__ import annotations

from pydantic import BaseModel


def upsert[ModelT: BaseModel](
    items: tuple[ModelT, ...], item: ModelT, key: str
) -> tuple[ModelT, ...]:
    return tuple(
        sorted(
            (*[x for x in items if getattr(x, key) != getattr(item, key)], item),
            key=lambda x: str(getattr(x, key)),
        )
    )


def remove[ModelT: BaseModel](
    items: tuple[ModelT, ...], key: str, identity: str
) -> tuple[ModelT, ...]:
    return tuple(x for x in items if getattr(x, key) != identity)


__all__ = ["remove", "upsert"]
