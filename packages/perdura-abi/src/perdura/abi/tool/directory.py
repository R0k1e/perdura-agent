"""Agent-visible Tool catalog projected as a dotted-path tree.

Architecture boundary: docs/architecture/agent-visible-tool-surfaces.md.
This module owns the pure dotted-path -> tree projection of ``ToolSpec``
entries. Callers supply the visible flat sequence and receive a deterministic
forest; the projection does not evaluate permissions.

A node's ``node_id`` is the dot-joined path from a forest root to that node.
It is a prefix of one or more ``ToolSpec.qualified_name`` values and equals
that qualified name when the node carries the corresponding Tool. These
identifiers organize catalog navigation; authorization uses the canonical
objects prepared for each actual effect.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from perdura.abi.tool.specification import ToolSpec
from pydantic import BaseModel, ConfigDict


class ToolDirectoryNode(BaseModel):
    """One node of the agent-visible Tool catalog forest.

    ``is_leaf`` is a tree-shape fact (this node has no children); it is
    independent of whether ``tool`` is populated. A dotted module path can be
    both a registered Tool and the parent of other Tools at once (e.g. a
    top-level Tool literally named ``task`` next to a module ``task`` that
    owns ``task.create``) -- in that case ``is_leaf`` is ``False`` but
    ``tool`` still carries the Tool reachable at exactly this path.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: str
    display_name: str
    is_leaf: bool
    children: tuple[ToolDirectoryNode, ...] = ()
    tool: ToolSpec | None = None


def _tool_path_segments(spec: ToolSpec) -> tuple[str, ...]:
    if not spec.module:
        return (spec.name,)
    return (*spec.module.split("."), spec.name)


@dataclass
class _MutableDirectoryNode:
    segment: str
    tool: ToolSpec | None = None
    children: dict[str, _MutableDirectoryNode] = field(default_factory=dict)


def _insert(
    nodes: dict[str, _MutableDirectoryNode],
    segments: Sequence[str],
    spec: ToolSpec,
) -> None:
    head = segments[0]
    child = nodes.setdefault(head, _MutableDirectoryNode(head))
    if len(segments) == 1:
        child.tool = spec
        return
    _insert(child.children, segments[1:], spec)


def _freeze(node: _MutableDirectoryNode, *, path: tuple[str, ...]) -> ToolDirectoryNode:
    children = tuple(
        _freeze(child, path=(*path, segment))
        for segment, child in sorted(node.children.items())
    )
    return ToolDirectoryNode(
        node_id=".".join(path),
        display_name=path[-1],
        is_leaf=not children,
        children=children,
        tool=node.tool,
    )


def build_tool_directory_tree(
    specs: Sequence[ToolSpec],
) -> tuple[ToolDirectoryNode, ...]:
    """Build the agent-visible Tool catalog forest from registered ToolSpecs.

    Pure projection: splits each ``ToolSpec.qualified_name`` on ``.`` and
    groups the segments into nested directory nodes, one root per distinct
    first segment. Child order is sorted by segment for a deterministic tree.

    Raises ``ValueError`` when two input specs share a ``qualified_name`` --
    the Plugin Registry already forbids this at registration time
    (``PluginRegistry._register_tool_spec_if_missing``), so a caller sourcing
    ``specs`` from the live registry never triggers it; this only guards
    direct callers (e.g. property tests) that assemble a spec sequence
    themselves.
    """
    seen_qualified_names: set[str] = set()
    roots: dict[str, _MutableDirectoryNode] = {}
    for spec in specs:
        qualified_name = spec.qualified_name
        if qualified_name in seen_qualified_names:
            raise ValueError(
                "directory.py:build_tool_directory_tree: duplicate qualified_name "
                f"in input specs; qualified_name={qualified_name!r}"
            )
        seen_qualified_names.add(qualified_name)
        _insert(roots, _tool_path_segments(spec), spec)
    return tuple(
        _freeze(node, path=(segment,)) for segment, node in sorted(roots.items())
    )


__all__ = ["ToolDirectoryNode", "build_tool_directory_tree"]
