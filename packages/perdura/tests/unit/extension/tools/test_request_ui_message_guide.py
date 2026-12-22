from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    EndpointAuthorityBinding,
)
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.plugin.request_ui_guide import (
    REQUEST_UI_PRODUCT_MESSAGE,
    request_ui_authoring_guide,
)
from perdura.primitive.identities import (
    ChannelId,
    MessageId,
    OccurredAt,
)

_DASHBOARD_USER_ENDPOINT_ID = dashboard_endpoint_id("dashboard-user")
_DASHBOARD_USER_AUTHORITY_BINDING = EndpointAuthorityBinding(
    endpoint_id=_DASHBOARD_USER_ENDPOINT_ID,
    authority=MessageAuthority.USER,
)


@pytest.fixture(scope="module")
def tool_docs():
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(
                VFSDispatcher(),
                browser_driver=None,
            ),
        )
    )
    return registry.build_tool_docs_snapshot()


def _message(text: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("request-ui-message"),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=_DASHBOARD_USER_ENDPOINT_ID,
            ),
            at=OccurredAt(1.0),
        ),
        data=MessagePosted(
            channel_id=ChannelId("dashboard"),
            sender_endpoint_id=_DASHBOARD_USER_ENDPOINT_ID,
            content=TextMessageContent(
                kind=MessageContentKind.TEXT,
                text=text,
            ),
            attachments=(),
            origin=None,
        ),
    )


def _rendered_line(tool_docs) -> str:
    (line,) = request_ui_authoring_guide(
        _message(REQUEST_UI_PRODUCT_MESSAGE),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )
    return line


def test_exact_request_ui_product_message_routes_to_plugin_authoring(tool_docs) -> None:
    line = _rendered_line(tool_docs)
    assert "skill.activate" in line


def test_request_ui_product_message_matches_under_a_different_case(tool_docs) -> None:
    (line,) = request_ui_authoring_guide(
        _message(REQUEST_UI_PRODUCT_MESSAGE.upper()),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )
    assert "skill.activate" in line


def test_an_ordinary_sentence_carrying_the_marker_also_routes(tool_docs) -> None:
    """REQUEST-UI-001: a user typing the same request in their own words

    reaches the same guide the Dashboard's exact wire message does.
    """
    (line,) = request_ui_authoring_guide(
        _message("Can you create a per-job UI for me?"),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )
    assert "skill.activate" in line


def test_text_with_no_marker_does_not_match(tool_docs) -> None:
    for text in (
        "Create a plugin UI.",
        "Let's discuss the dashboard redesign.",
    ):
        assert (
            request_ui_authoring_guide(
                _message(text), AgentViewContext(tool_docs_snapshot=tool_docs)
            )
            == ()
        )


def test_no_tool_docs_snapshot_renders_nothing() -> None:
    """A guide never points at a call the current view carries no docs for."""

    assert (
        request_ui_authoring_guide(
            _message(REQUEST_UI_PRODUCT_MESSAGE),
            AgentViewContext(),
        )
        == ()
    )


def test_a_message_carrying_the_marker_under_the_wrong_target_name_does_not_match() -> (
    None
):
    wrong_target = Message(
        meta=MessageMeta(
            id=MessageId("request-ui-message"),
            name=parse_message_name("some.other.message"),
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=_DASHBOARD_USER_ENDPOINT_ID,
            ),
            at=OccurredAt(1.0),
        ),
        data=MessagePosted(
            channel_id=ChannelId("dashboard"),
            sender_endpoint_id=_DASHBOARD_USER_ENDPOINT_ID,
            content=TextMessageContent(
                kind=MessageContentKind.TEXT,
                text=REQUEST_UI_PRODUCT_MESSAGE,
            ),
            attachments=(),
            origin=None,
        ),
    )

    assert wrong_target.meta.name != MESSAGE_POSTED
    assert request_ui_authoring_guide(wrong_target, AgentViewContext()) == ()
