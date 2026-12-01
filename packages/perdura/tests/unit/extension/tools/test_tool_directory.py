"""Behavior tests for the pure Tool catalog tree projection."""

from __future__ import annotations

from collections.abc import Iterable

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.directory import ToolDirectoryNode, build_tool_directory_tree
from perdura.abi.tool.specification import (
    ToolCallKind,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
)


def _spec(qualified_name: str) -> ToolSpec:
    module, separator, name = qualified_name.rpartition(".")
    return ToolSpec(
        name=name,
        module=module if separator else "",
        description="test tool",
        tier=ToolTier.SIGNED,
        signature="tool() -> None",
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.NONE,
        gist=ToolGist.VALUE,
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )


def _leaf_node_ids(nodes: Iterable[ToolDirectoryNode]) -> set[str]:
    found: set[str] = set()
    for node in nodes:
        if node.is_leaf:
            found.add(node.node_id)
        found |= _leaf_node_ids(node.children)
    return found


_SEGMENT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=6)
_PATH = st.lists(_SEGMENT, min_size=1, max_size=4).map(tuple)


def _antichain(paths: set[tuple[str, ...]]) -> set[tuple[str, ...]]:
    """Drop every path that is a strict dotted-prefix of another in the set.

    build_tool_directory_tree's "leaf set equals the input identifiers"
    property only holds when no input qualified_name is itself a directory
    prefix of another (that pathological case is covered separately by
    test_a_leaf_tool_can_also_be_a_directory_prefix). Real registrations
    never produce it (no builtin ToolSpec.qualified_name is a strict prefix
    of another), so this strategy generates the realistic domain.
    """
    return {
        path
        for path in paths
        if not any(
            other != path and len(other) > len(path) and other[: len(path)] == path
            for other in paths
        )
    }


@given(st.sets(_PATH, min_size=0, max_size=25))
def test_leaf_set_equals_the_input_identifiers_for_a_prefix_free_set(
    paths: set[tuple[str, ...]],
) -> None:
    qualified_names = {".".join(path) for path in _antichain(paths)}
    specs = tuple(_spec(name) for name in qualified_names)

    forest = build_tool_directory_tree(specs)

    assert _leaf_node_ids(forest) == qualified_names


@given(st.sets(_PATH, min_size=1, max_size=25))
def test_node_path_reconstruction_matches_the_original_identifier(
    paths: set[tuple[str, ...]],
) -> None:
    specs = tuple(_spec(".".join(path)) for path in _antichain(paths))

    forest = build_tool_directory_tree(specs)

    def _walk(nodes: tuple[ToolDirectoryNode, ...], prefix: tuple[str, ...]) -> None:
        for node in nodes:
            expected = ".".join((*prefix, node.display_name))
            assert node.node_id == expected
            _walk(node.children, (*prefix, node.display_name))

    _walk(forest, ())


def test_empty_catalog_builds_an_empty_forest() -> None:
    assert build_tool_directory_tree(()) == ()


def test_single_level_module_has_no_nesting() -> None:
    specs = (_spec("info"), _spec("mcp.connect"))

    forest = build_tool_directory_tree(specs)

    by_id = {node.node_id: node for node in forest}
    assert by_id["info"].is_leaf
    assert by_id["info"].tool is not None
    assert not by_id["mcp"].is_leaf
    assert by_id["mcp"].tool is None
    assert [child.node_id for child in by_id["mcp"].children] == ["mcp.connect"]


def test_deep_nesting_builds_one_chain_per_ancestor() -> None:
    forest = build_tool_directory_tree((_spec("events.source.timer.after"),))

    assert [node.node_id for node in forest] == ["events"]
    events = forest[0]
    assert [c.node_id for c in events.children] == ["events.source"]
    source = events.children[0]
    assert [c.node_id for c in source.children] == ["events.source.timer"]
    timer = source.children[0]
    assert [c.node_id for c in timer.children] == ["events.source.timer.after"]
    after = timer.children[0]
    assert after.is_leaf
    assert after.tool is not None
    assert after.tool.qualified_name == "events.source.timer.after"


def test_same_leaf_name_under_different_parents_stays_two_nodes() -> None:
    forest = build_tool_directory_tree(
        (_spec("comms.email.setup.begin"), _spec("comms.feishu.setup.begin"))
    )

    im = next(node for node in forest if node.node_id == "comms")
    email_setup = next(n for n in im.children if n.node_id == "comms.email").children[0]
    feishu_setup = next(n for n in im.children if n.node_id == "comms.feishu").children[
        0
    ]
    assert email_setup.children[0].node_id == "comms.email.setup.begin"
    assert feishu_setup.children[0].node_id == "comms.feishu.setup.begin"
    assert email_setup.children[0].display_name == feishu_setup.children[0].display_name


def test_a_leaf_tool_can_also_be_a_directory_prefix() -> None:
    forest = build_tool_directory_tree((_spec("task"), _spec("task.create")))

    assert len(forest) == 1
    task_node = forest[0]
    assert task_node.node_id == "task"
    assert task_node.tool is not None
    assert task_node.tool.qualified_name == "task"
    assert not task_node.is_leaf
    assert [c.node_id for c in task_node.children] == ["task.create"]
    assert task_node.children[0].is_leaf
    assert task_node.children[0].tool is not None


def test_duplicate_qualified_name_is_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate qualified_name"):
        build_tool_directory_tree((_spec("task"), _spec("task")))
