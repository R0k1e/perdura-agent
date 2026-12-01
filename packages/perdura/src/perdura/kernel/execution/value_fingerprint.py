"""A digest of one namespace value, for telling whether the value changed.

A value excerpt is bounded, so two different values can read the same. The
fingerprint covers the whole value and is taken where the value lives, in the
sandbox, beside the excerpt.

Equal builtin containers fingerprint equal however they were built: a dict or a
set does not depend on its insertion order, and sharing one member between two
places does not differ from holding two equal members. A builtin is read by its
exact type, so a walk runs no Agent-owned method on one. Any other object is
digested through its pickle; one that cannot be pickled, like a Handle nested in
a container, is known only by its type, so a change inside it is not seen.
"""

from __future__ import annotations

import pickle
from hashlib import blake2b
from pickle import PickleBuffer
from typing import Final

from perdura.kernel.execution.handle_introspection import is_handle_value

_DIGEST_BYTES: Final = 16
_CYCLE_DIGEST: Final = blake2b(b"cycle", digest_size=_DIGEST_BYTES).digest()


def _leaf(kind: bytes, *parts: bytes | bytearray | PickleBuffer) -> bytes:
    hasher = blake2b(kind, digest_size=_DIGEST_BYTES)
    for part in parts:
        hasher.update(b"\0")
        hasher.update(part.raw() if isinstance(part, PickleBuffer) else part)
    return hasher.digest()


def _type_digest(value: object) -> bytes:
    kind = type(value)
    return _leaf(b"type", f"{kind.__module__}.{kind.__qualname__}".encode())


def _object_digest(value: object) -> bytes:
    if is_handle_value(value):
        return _type_digest(value)
    buffers: list[PickleBuffer] = []
    # Pickling runs the object's own hooks, any of which may raise anything.
    try:
        stream = pickle.dumps(value, protocol=5, buffer_callback=buffers.append)
        return _leaf(b"object", stream, *buffers)
    except Exception:
        return _type_digest(value)


class _Walk:
    """One value's traversal, digesting each shared member once."""

    def __init__(self) -> None:
        self._digests: dict[int, bytes] = {}
        self._on_path: set[int] = set()

    def digest(self, value: object) -> bytes:
        kind = type(value)
        if value is None or kind is bool:
            return _leaf(b"constant", repr(value).encode())
        if kind is int and isinstance(value, int):
            return _leaf(b"int", hex(value).encode())
        if kind is float or kind is complex:
            return _leaf(kind.__name__.encode(), repr(value).encode())
        if kind is str and isinstance(value, str):
            return _leaf(b"str", value.encode("utf-8", "surrogatepass"))
        if isinstance(value, bytes | bytearray) and kind in (bytes, bytearray):
            return _leaf(kind.__name__.encode(), value)
        if kind not in (list, tuple, dict, set, frozenset):
            return _object_digest(value)
        identity = id(value)
        known = self._digests.get(identity)
        if known is not None:
            return known
        if identity in self._on_path:
            return _CYCLE_DIGEST
        self._on_path.add(identity)
        computed = self._container_digest(value)
        self._on_path.discard(identity)
        self._digests[identity] = computed
        return computed

    def _container_digest(self, value: object) -> bytes:
        if isinstance(value, list | tuple):
            members = [self.digest(member) for member in value]
        elif isinstance(value, dict):
            members = sorted(
                self.digest(key) + self.digest(member) for key, member in value.items()
            )
        elif isinstance(value, set | frozenset):
            members = sorted(self.digest(member) for member in value)
        else:
            raise TypeError(
                "value_fingerprint: not a builtin container; "
                f"type={type(value).__name__!r}"
            )
        return _leaf(type(value).__name__.encode(), *members)


def value_fingerprint(value: object) -> str:
    """The hex digest of one whole value.

    A value nested too deeply to walk is known only by its type.
    """

    try:
        return _Walk().digest(value).hex()
    except RecursionError:
        return _type_digest(value).hex()


__all__ = ["value_fingerprint"]
