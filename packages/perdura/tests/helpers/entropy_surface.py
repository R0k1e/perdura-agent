"""Shared helpers for preserving the interpreter entropy surface in tests."""

from __future__ import annotations

import os
import random
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

MISSING = object()


@dataclass(frozen=True)
class EntropySurfaceSnapshot:
    os_urandom: object
    os_getrandom: object
    random_urandom: object
    extra_os_attrs: tuple[tuple[str, object], ...]


def snapshot_entropy_surface(
    *,
    extra_os_attributes: Sequence[str] = (),
) -> EntropySurfaceSnapshot:
    """Capture the current interpreter entropy-related call surface."""
    extra_os_attrs = tuple(
        (name, os.__dict__.get(name, MISSING)) for name in extra_os_attributes
    )
    return EntropySurfaceSnapshot(
        os_urandom=os.__dict__["urandom"],
        os_getrandom=os.__dict__.get("getrandom", MISSING),
        random_urandom=random.__dict__["_urandom"],
        extra_os_attrs=extra_os_attrs,
    )


def restore_entropy_surface(snapshot: EntropySurfaceSnapshot) -> None:
    """Restore a snapshot captured with snapshot_entropy_surface()."""
    os.__dict__["urandom"] = snapshot.os_urandom
    _restore_optional_os_attr("getrandom", snapshot.os_getrandom)
    random.__dict__["_urandom"] = snapshot.random_urandom
    for name, value in snapshot.extra_os_attrs:
        _restore_optional_os_attr(name, value)


@contextmanager
def preserved_entropy_surface(
    *,
    extra_os_attributes: Sequence[str] = (),
) -> Iterator[EntropySurfaceSnapshot]:
    """Restore the interpreter entropy surface after the wrapped test block."""
    snapshot = snapshot_entropy_surface(extra_os_attributes=extra_os_attributes)
    try:
        yield snapshot
    finally:
        restore_entropy_surface(snapshot)


def _restore_optional_os_attr(name: str, value: object) -> None:
    if value is MISSING:
        os.__dict__.pop(name, None)
        return
    os.__dict__[name] = value
