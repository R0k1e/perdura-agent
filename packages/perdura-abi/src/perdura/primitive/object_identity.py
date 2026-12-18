"""Short prefixed object identifiers: a kind prefix plus 12 base32 characters."""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable
from enum import StrEnum

_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"  # pragma: allowlist secret
_BODY_LENGTH = 12
_MAX_COLLISION_RETRIES = 64
_SHORT_PATTERN = re.compile(r"^[macwosfer]_[a-z2-7]{12}$")
_LEGACY_PATTERN = re.compile(r"^\S+$")


class ObjectKind(StrEnum):
    """Object kinds and the one-letter prefix each carries."""

    MESSAGE = "m"
    WORK_ITEM = "w"
    AGENT = "a"
    CHANNEL = "c"
    OPERATION = "o"
    FILE = "f"
    SUBSCRIPTION = "s"
    CONTEXT_ENTRY = "e"
    CODE_RUN = "r"


def new_object_id(kind: ObjectKind) -> str:
    """Return a fresh random identifier such as ``w_3k9xqa7m2pdt``."""

    body = "".join(secrets.choice(_ALPHABET) for _ in range(_BODY_LENGTH))
    return f"{kind.value}_{body}"


def allocate_object_id(kind: ObjectKind, is_taken: Callable[[str], bool]) -> str:
    """Return a fresh identifier that ``is_taken`` does not report as stored.

    The creating transaction of the object's single writer supplies
    ``is_taken`` (a primary-key probe); a collision regenerates and never
    overwrites. Exhausting the retries raises instead of reusing an identifier.
    """

    for _ in range(_MAX_COLLISION_RETRIES):
        candidate = new_object_id(kind)
        if not is_taken(candidate):
            return candidate
    raise RuntimeError(
        "allocate_object_id: no free identifier after "
        f"{_MAX_COLLISION_RETRIES} attempts; kind={kind.value}"
    )


def is_short_object_id(value: object, kind: ObjectKind | None = None) -> bool:
    """Return whether ``value`` is a short identifier, of ``kind`` when given."""

    if not isinstance(value, str) or not _SHORT_PATTERN.fullmatch(value):
        return False
    return kind is None or value[0] == kind.value


def is_valid_object_id(value: object) -> bool:
    """Accept both the short form and any identifier stored in the long form."""

    return isinstance(value, str) and bool(_LEGACY_PATTERN.fullmatch(value))


__all__ = [
    "ObjectKind",
    "allocate_object_id",
    "is_short_object_id",
    "is_valid_object_id",
    "new_object_id",
]
