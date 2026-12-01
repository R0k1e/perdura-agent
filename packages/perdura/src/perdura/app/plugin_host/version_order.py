"""Canonical ordering for plugin and descriptor version strings."""

from __future__ import annotations

import re

_VERSION_TOKEN_PATTERN = re.compile(r"\d+|[^\d]+")


def version_sort_key(version: str) -> tuple[tuple[int, int, str], ...]:
    parts: list[tuple[int, int, str]] = []
    for token in _VERSION_TOKEN_PATTERN.findall(version):
        if token.isdigit():
            parts.append((0, int(token), ""))
            continue
        parts.append((1, 0, token))
    return tuple(parts)


__all__ = ["version_sort_key"]
