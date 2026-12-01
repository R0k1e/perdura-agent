"""A Mailbox item kind an available module delivers is looked up by its own name.

The Agent holds an item whose meta['name'] is, say, event.fired; man() of that
name describes it wherever the module delivering it is available, and is the
ordinary unknown answer where it is not.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import builtin_registry
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.plugins.tool.docs import render_info
from perdura.primitive.identities import ContextId

_LAYERS = (AgentRole.PERSONAL, AgentRole.WORKSPACE, AgentRole.CHILD)
_EVENT_ITEMS = (
    "event.fired",
    "event.timer_missed",
    "event.source_unavailable",
    "event.source_restored",
)


def _snapshot(depth: int):
    nodes: list[ContextRecord] = []
    for index in range(depth):
        nodes.append(
            ContextRecord(
                context_id=ContextId(f"agent-{index}"),
                parent_context_id=None if not nodes else nodes[-1].context_id,
                layer=_LAYERS[min(index, 2)],
                goal="Work",
            )
        )
    return builtin_registry().build_context_tool_docs_snapshot(
        resolve_context(ContextLineage(nodes=tuple(nodes)))
    )


@pytest.mark.parametrize("depth", [2, 3], ids=["workspace", "child"])
def test_every_item_the_events_page_names_is_described_by_its_own_name(
    depth: int,
) -> None:
    snapshot = _snapshot(depth)
    page = str(render_info("events", tool_docs_snapshot=snapshot))

    for name in _EVENT_ITEMS:
        assert name in page
        doc = render_info(name, tool_docs_snapshot=snapshot)
        assert doc.kind == "item"
        assert doc.target == name


def test_an_item_of_a_module_the_agent_lacks_is_unknown() -> None:
    snapshot = _snapshot(1)

    assert {
        render_info(name, tool_docs_snapshot=snapshot).kind for name in _EVENT_ITEMS
    } == {render_info("no.such.item", tool_docs_snapshot=snapshot).kind}
