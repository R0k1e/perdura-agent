"""The request-ui authoring guide fires only for a user's message.

``dev.perdura/plugin.py`` registers a Requester-gated wrapper around
``request_ui_guide.request_ui_authoring_guide`` (changes/
a-mailbox-item-is-written-for-its-reader, MBX-002/MBX-015): the raw guide
matches on message text alone and would otherwise fire for the viewing
Context's own posted message too. This test loads the real "plugin" builtin
Plugin registration and resolves the actual registered contributor, rather
than importing a private function by name, since ``dev.perdura`` is not an
ordinary importable package path.
"""

from __future__ import annotations

from helpers.builtin_plugins import load_builtin_plugin
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    EndpointAuthorityBinding,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.plugin.request_ui_guide import REQUEST_UI_PRODUCT_MESSAGE
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
)

_USER_ENDPOINT_ID = dashboard_endpoint_id("child-context")
_PARENT_CONTEXT_ENDPOINT_ID = context_endpoint_id("parent-context")
_CHILD_CONTEXT_ENDPOINT_ID = context_endpoint_id("child-context")
# Every registered endpoint's resolved authority. Both Context endpoints are
# AGENT, so neither the viewer's own message nor its parent's message is a
# user request.
_ENDPOINT_AUTHORITIES = (
    EndpointAuthorityBinding(
        endpoint_id=_USER_ENDPOINT_ID, authority=MessageAuthority.USER
    ),
    EndpointAuthorityBinding(
        endpoint_id=_PARENT_CONTEXT_ENDPOINT_ID,
        authority=MessageAuthority.AGENT,
        context_id=ContextId("parent-context"),
    ),
    EndpointAuthorityBinding(
        endpoint_id=_CHILD_CONTEXT_ENDPOINT_ID,
        authority=MessageAuthority.AGENT,
        context_id=ContextId("child-context"),
    ),
)


def _resolved_request_ui_contributor(registry: PluginRegistry):
    matches = [
        registration.contribution.contributor
        for registration in registry.message_guide_registry.registrations()
        if registration.contribution.target == MESSAGE_POSTED
        and registration.contribution.contributor_id == "request-ui-authoring"
    ]
    assert len(matches) == 1
    return matches[0]


def _plugin_registry() -> PluginRegistry:
    registry = PluginRegistry()
    driver_registry = RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None)
    load_builtin_plugin(
        PluginContext(
            plugin_name="plugin",
            registry=registry,
            driver_registry=driver_registry,
        ),
        "plugin",
    )
    # The requester-gated wrapper's guide (changes/
    # a-mailbox-item-is-written-for-its-reader, MBX-002) renders a live call
    # through render_next_calls_guide, so the snapshot this registry builds
    # must also carry skill.activate's real contract -- loaded from the
    # separate "skill" builtin package, not "plugin". The "tool-context" package
    # declares the `workspace` module that `workspace.plugins` is a child of.
    for name in ("skill", "tool-context"):
        load_builtin_plugin(
            PluginContext(
                plugin_name=name,
                registry=registry,
                driver_registry=driver_registry,
                shell_runtime=default_shell_runtime_services(),
            ),
            name,
        )
    return registry


def _posted_from(sender: EndpointId) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("request-ui-message"),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=sender
            ),
            at=OccurredAt(1.0),
        ),
        data=MessagePosted(
            channel_id=ChannelId("dashboard"),
            sender_endpoint_id=sender,
            content=TextMessageContent(
                kind=MessageContentKind.TEXT,
                text=REQUEST_UI_PRODUCT_MESSAGE,
            ),
            attachments=(),
            origin=None,
        ),
    )


def _context(registry: PluginRegistry) -> AgentViewContext:
    return AgentViewContext(
        tool_docs_snapshot=registry.build_tool_docs_snapshot(),
        viewer_endpoint_id=_CHILD_CONTEXT_ENDPOINT_ID,
        requester_endpoint_id=_PARENT_CONTEXT_ENDPOINT_ID,
        endpoint_authorities=_ENDPOINT_AUTHORITIES,
    )


def test_the_guide_fires_for_a_users_message() -> None:
    registry = _plugin_registry()
    contributor = _resolved_request_ui_contributor(registry)

    guide = contributor(_posted_from(_USER_ENDPOINT_ID), _context(registry))

    assert len(guide) == 1


def test_the_guide_adds_nothing_for_the_viewing_tasks_own_message() -> None:
    """MBX-002/MBX-015: the marker text alone used to be enough to fire this
    guide, even on the Context's own posted message."""

    registry = _plugin_registry()
    contributor = _resolved_request_ui_contributor(registry)

    guide = contributor(_posted_from(_CHILD_CONTEXT_ENDPOINT_ID), _context(registry))

    assert guide == ()


def test_the_guide_adds_nothing_for_the_parent_tasks_message() -> None:
    """A parent Context's message is agent data and asks for nothing."""

    registry = _plugin_registry()
    contributor = _resolved_request_ui_contributor(registry)

    guide = contributor(_posted_from(_PARENT_CONTEXT_ENDPOINT_ID), _context(registry))

    assert guide == ()
