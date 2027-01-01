"""Context opening owns its operator Channel and exact parent communication."""

from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.context.rows import CHANNEL, ENDPOINT, MEMBERSHIP
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio


async def _opened(path: Path, context_id: ContextId, parent: ContextId | None = None):
    """The Channels, members and endpoints a newly opened Context holds."""

    context = await open_lived_context(
        path / "context.db", context_id=context_id, parent=parent
    )
    try:
        return await context.read(
            lambda rows: (rows.all(CHANNEL), rows.all(MEMBERSHIP), rows.all(ENDPOINT))
        )
    finally:
        await context.close()


def _members(memberships, channel_id):
    return {item.endpoint_id for item in memberships if item.channel_id == channel_id}


async def test_a_root_context_opens_one_operator_channel(tmp_path: Path) -> None:
    context_id = ContextId("root")
    channels, memberships, _ = await _opened(tmp_path, context_id)

    assert len(channels) == 1
    assert channels[0].definition.channel_id == operator_channel_id(context_id)
    assert str(channels[0].definition.name) == "Conversation"
    assert _members(memberships, operator_channel_id(context_id)) == {
        context_endpoint_id(context_id),
        dashboard_endpoint_id(context_id),
    }


async def test_a_child_context_opens_parent_communication_before_its_operator_channel(
    tmp_path: Path,
) -> None:
    parent_id, child_id = ContextId("parent"), ContextId("child")
    channels, memberships, _ = await _opened(tmp_path, child_id, parent_id)

    parent_channel_id = parent_context_channel_id(child_id, parent_id)
    held = {item.definition.channel_id: item for item in channels}
    assert set(held) == {parent_channel_id, operator_channel_id(child_id)}
    assert str(held[parent_channel_id].definition.name) == "Parent conversation"
    assert (
        held[parent_channel_id].created_at
        <= held[operator_channel_id(child_id)].created_at
    )
    assert _members(memberships, parent_channel_id) == {
        context_endpoint_id(child_id),
        context_endpoint_id(parent_id),
    }


async def test_siblings_have_distinct_parent_channels_and_exact_membership(
    tmp_path: Path,
) -> None:
    parent_id = ContextId("parent")
    first_id, second_id = ContextId("first"), ContextId("second")
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    _, first, _ = await _opened(tmp_path / "first", first_id, parent_id)
    _, second, _ = await _opened(tmp_path / "second", second_id, parent_id)

    first_channel_id = parent_context_channel_id(first_id, parent_id)
    second_channel_id = parent_context_channel_id(second_id, parent_id)
    assert first_channel_id != second_channel_id
    assert _members(first, first_channel_id) == {
        context_endpoint_id(first_id),
        context_endpoint_id(parent_id),
    }
    assert _members(second, second_channel_id) == {
        context_endpoint_id(second_id),
        context_endpoint_id(parent_id),
    }


async def test_context_opening_facts_have_stable_identity_for_the_same_intent(
    tmp_path: Path,
) -> None:
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    child, parent = ContextId("child"), ContextId("parent")

    assert await _opened(tmp_path / "first", child, parent) == await _opened(
        tmp_path / "second", child, parent
    )
