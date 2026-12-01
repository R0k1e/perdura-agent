from __future__ import annotations

from typing import Final

_DEFAULT_MAX_BODY_BYTES: Final[int] = 1_048_576
_RATE_WINDOW_SECONDS: Final[float] = 60.0
_WEAK_SECRET_VALUES: Final[frozenset[str]] = frozenset(
    {"", "secret", "test", "password", "changeme", "token"}
)

__all__ = [
    "_DEFAULT_MAX_BODY_BYTES",
    "_RATE_WINDOW_SECONDS",
    "_WEAK_SECRET_VALUES",
]
