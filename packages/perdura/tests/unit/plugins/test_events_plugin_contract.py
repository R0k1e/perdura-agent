"""Behavior contract for the canonical Events agent surface."""

from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.syscall import SyscallResult
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.events import TimerEverySource
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.events.tool_guide import events_subscribe_payload_guide
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.events.events import (
    EventSubscriptionHandle,
    FileWatchSourceTool,
    MsgActionBuilderTool,
    SubscribeTool,
    TimerAfterSourceTool,
    TimerAtSourceTool,
    TimerEverySourceTool,
    UnsubscribeTool,
    WebhookSourceTool,
)
from perdura.primitive.identities import (
    OperationId,
)


def test_a_msg_action_carries_its_content_as_text() -> None:
    action = MsgActionBuilderTool()(text="refresh the dashboard")

    assert action.model_dump(mode="json") == {
        "kind": "msg",
        "text": "refresh the dashboard",
    }


def test_event_source_builders_retain_timer_file_and_webhook() -> None:
    timer = TimerEverySourceTool()(5.0, max_fires=3)
    file_source = FileWatchSourceTool()(["workspace/*.txt"])
    webhook = WebhookSourceTool()("endpoint-1")

    assert timer.kind.value == "timer"
    assert timer.schedule.value == "every"
    assert file_source.kind.value == "file"
    assert webhook.kind.value == "webhook"


_FAR_INSTANT = 4102444800.0


@pytest.mark.parametrize(
    "instant",
    [
        _FAR_INSTANT,
        int(_FAR_INSTANT),
        "2100-01-01T08:00:00+08:00",
        "2100-01-01T00:00:00Z",
        datetime(2100, 1, 1, 8, tzinfo=timezone(timedelta(hours=8))),
    ],
)
def test_an_absolute_timer_admits_every_form_of_one_instant(instant: object) -> None:
    source = TimerAtSourceTool()(instant)

    assert source.schedule.value == "at"
    assert source.fire_at == _FAR_INSTANT
    assert source.model_dump(mode="json")["fire_at"] == _FAR_INSTANT


@pytest.mark.parametrize(
    "instant",
    [
        "2100-01-01T00:00:00",
        datetime(2100, 1, 1),
        "2100-01-01",
        True,
        float("nan"),
        -1.0,
    ],
)
def test_an_absolute_timer_refuses_a_value_that_names_no_instant(
    instant: object,
) -> None:
    with pytest.raises(ValueError, match="UTC offset"):
        TimerAtSourceTool()(instant)


def test_relative_timers_name_their_delay_seconds() -> None:
    """API-SHAPE-001: the parameter a caller predicts is `seconds`, not `delay_s`."""

    after = TimerAfterSourceTool()(seconds=15.0)
    every = TimerEverySourceTool()(seconds=30.0, max_fires=2)

    assert after.seconds == 15.0
    assert every.seconds == 30.0


def test_after_returns_an_every_source_bounded_at_one_fire() -> None:
    """`after` is durably `every(max_fires=1)`, not a separate type.

    The agent-facing call keeps its own name and signature; only what it returns
    changed.
    """

    after = TimerAfterSourceTool()(seconds=15.0)

    assert isinstance(after, TimerEverySource)
    assert after.max_fires == 1
    assert after.seconds == 15.0


@pytest.mark.anyio
async def test_awaiting_an_inert_timer_spec_raises_naming_subscribe() -> None:
    """API-SHAPE-002: awaiting a constructor's return value fails immediately."""

    spec = TimerAfterSourceTool()(seconds=15.0)

    with pytest.raises(TypeError, match=r"events\.subscribe"):
        await spec


@pytest.mark.anyio
async def test_awaiting_an_inert_msg_action_spec_raises_naming_subscribe() -> None:
    action = MsgActionBuilderTool()(text="hi")

    with pytest.raises(TypeError, match=r"events\.subscribe"):
        await action


@pytest.mark.anyio
@pytest.mark.parametrize("refused", ["", "   ", "two\nlines", "x" * 81])
async def test_subscribe_sends_a_short_name_and_refuses_one_that_is_not(
    refused: str,
) -> None:
    context = MagicMock()
    context.sys_call = AsyncMock(
        return_value={
            "subscription_id": "event:named",
            "source": {
                "kind": "timer",
                "schedule": "every",
                "seconds": 5,
                "max_fires": 1,
            },
            "action": {"kind": "msg", "text": "refresh the dashboard"},
        }
    )
    tool = SubscribeTool()
    tool.setup(context)
    source = TimerEverySourceTool()(5.0, max_fires=1)
    action = MsgActionBuilderTool()(text="refresh the dashboard")

    handle = await tool(source=source, action=action, name="  Morning check  ")

    context.sys_call.assert_awaited_once_with(
        "event.register_subscription",
        {
            "source": source.model_dump(mode="json"),
            "action": action.model_dump(mode="json"),
            "name": "Morning check",
        },
    )
    assert handle.subscription_id == "event:named"
    context.sys_call.reset_mock()
    with pytest.raises(ValueError):
        await tool(source=source, action=action, name=refused)
    context.sys_call.assert_not_awaited()


def test_event_control_surface_names_only_canonical_subscription_operations() -> None:
    assert SubscribeTool.contract.execution is not None
    assert "event.register_subscription" in SubscribeTool.contract.execution.kernel_ops
    unsubscribe = next(
        method
        for method in EventSubscriptionHandle.contract.methods
        if method.name == "unsubscribe"
    )
    assert unsubscribe.kernel_ops == frozenset({"event.cancel_subscription"})
    assert UnsubscribeTool.contract.execution is not None
    assert UnsubscribeTool.contract.execution.kernel_ops == unsubscribe.kernel_ops


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ({"subscription_id": "event:one"}, "cancelled"),
        ({"subscription_id": "event:one", "cancelled": False}, "already_ended"),
    ],
)
async def test_unsubscribe_by_id_sends_the_id_and_states_what_the_cancel_left(
    reply: dict[str, object], status: str
) -> None:
    context = MagicMock()
    context.sys_call = AsyncMock(return_value=reply)
    tool = UnsubscribeTool()
    tool.setup(context)

    assert await tool("event:one") == {"status": status}


@pytest.mark.anyio
@pytest.mark.parametrize("not_an_id", ["", "   ", None, 7])
async def test_unsubscribe_by_id_refuses_a_value_that_is_no_id(
    not_an_id: object,
) -> None:
    context = MagicMock()
    context.sys_call = AsyncMock()
    tool = UnsubscribeTool()
    tool.setup(context)

    with pytest.raises(ValueError):
        await tool(not_an_id)


def test_a_file_watch_source_takes_path_objects() -> None:
    source = FileWatchSourceTool()([PurePosixPath("notes/a.md"), "b.md"])

    assert source.paths == ("notes/a.md", "b.md")


@pytest.fixture(scope="module")
def tool_docs() -> ToolDocsSnapshot:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    return registry.build_tool_docs_snapshot()


def test_a_successful_subscribe_result_guides_to_unsubscribe(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """FLOW-CHAIN-002 (ACTION mode, second point)."""
    row = PluginToolResultPayload(
        operation_id=OperationId("operation-1"),
        tool_name="events.subscribe",
        result=SyscallResult(value={"subscription_id": "subscription-1"}),
    )

    guide = events_subscribe_payload_guide(
        row, AgentViewContext(tool_docs_snapshot=tool_docs)
    )

    assert guide == ()
    unsubscribe = next(
        method
        for handle in tool_docs.handle_specs
        if handle.handle_type == "EventSubscriptionHandle"
        for method in handle.methods
        if method.name == "unsubscribe"
    )
    assert unsubscribe.kernel_ops == frozenset({"event.cancel_subscription"})


def test_a_different_events_tool_result_adds_nothing(
    tool_docs: ToolDocsSnapshot,
) -> None:
    row = PluginToolResultPayload(
        operation_id=OperationId("operation-1"),
        tool_name="events.list_subscriptions",
        result=SyscallResult(value=[]),
    )

    assert (
        events_subscribe_payload_guide(
            row, AgentViewContext(tool_docs_snapshot=tool_docs)
        )
        == ()
    )
