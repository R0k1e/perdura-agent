"""Shared plugin-dependency topology.

Single authority for ordering plugins by their declared dependencies and for
detecting cycles. The loader uses the order to load dependencies first and
rejects cycles; the validator reports the same cycles as violations.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence


def resolve_dependency_order(
    names: Sequence[str],
    dependencies: Mapping[str, frozenset[str]],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (ordered, cyclic).

    `ordered` lists names so every in-set dependency precedes its dependents,
    with input order as the stable tie-break. `cyclic` lists the names that
    could not be ordered because they take part in a dependency cycle.
    Dependencies not present in `names` are ignored (their absence is a separate
    concern surfaced elsewhere).
    """
    in_set = set(names)
    pending = {
        name: {
            dependency
            for dependency in dependencies.get(name, frozenset())
            if dependency in in_set
        }
        for name in names
    }
    ordered: list[str] = []
    resolved: set[str] = set()
    remaining = list(names)
    while remaining:
        still: list[str] = []
        for name in remaining:
            if pending[name] <= resolved:
                ordered.append(name)
                resolved.add(name)
            else:
                still.append(name)
        if len(still) == len(remaining):
            return tuple(ordered), tuple(sorted(still))
        remaining = still
    return tuple(ordered), ()


__all__ = ["resolve_dependency_order"]
