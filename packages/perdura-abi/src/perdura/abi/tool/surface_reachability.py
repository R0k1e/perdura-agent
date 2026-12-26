"""Pure Handle-spec reachability walk and absent-tool message shared with the sandbox."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from perdura.abi.tool.specification import HandleSpec


def reachable_handle_specs(
    root_handle_types: Sequence[str],
    spec_for_type: Callable[[str], HandleSpec | None],
) -> list[HandleSpec]:
    """Handle specs reachable from roots via method and attribute Handle edges.

    A module owns the handles its tools return, plus the handles those handles'
    methods or pure attributes produce, so the catalog lists every
    method an agent can reach from the module's entrypoints. ``spec_for_type``
    answers ``None`` for a type it does not declare; that type is skipped. The
    catalog passes its snapshot's specs; the sandbox passes its declared
    Handle-class registry, so both walk the same edges.
    """
    seen: set[str] = set()
    ordered: list[HandleSpec] = []
    frontier = list(root_handle_types)
    while frontier:
        handle_type = frontier.pop(0)
        if handle_type in seen:
            continue
        seen.add(handle_type)
        spec = spec_for_type(handle_type)
        if spec is None:
            continue
        ordered.append(spec)
        frontier.extend(attribute.return_handle_type for attribute in spec.attributes)
        frontier.extend(
            method.return_handle_type
            for method in spec.methods
            if method.return_handle_type
        )
        reader = spec.result_reader()
        if reader is not None and reader.return_handle_type:
            frontier.append(reader.return_handle_type)
    return ordered


def absent_name_statement(name: str, instead: str) -> str:
    """What the Agent reads about a Tool this process does not have."""

    return f"{name} is not available to code. {instead}"


__all__ = [
    "absent_name_statement",
    "reachable_handle_specs",
]
