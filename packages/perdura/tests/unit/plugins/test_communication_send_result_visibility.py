"""GTE-SEND-001/002: a successful send is carried by its receipt, once.

``communication.message_posted`` -- the receipt of the message the calling Run
just committed -- is the informative item, so the bare tool-result row of a
successful ``reply()``/``send()`` (a ``CommunicationMessageHandle`` reference)
is not admitted to that Run's Mailbox. A refused or failed send has no receipt,
so its tool result stays the sole carrier of the failure. The recorded fact is
still minted; only its admission narrows.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import (
    builtin_plugin_message_artifacts,
    register_standard_plugins,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.notice.message_visibility import MessageVisibilityContext
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.abi.tool.communication_message import COMMUNICATION_MESSAGE_HANDLE_TYPE
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.tool.communication_send_result_visibility import (
    admits_only_a_refused_or_failed_send,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from pydantic import BaseModel


class _EmptyCommittedState(BaseModel):
    """A trivial concrete stand-in; the predicate under test never reads it."""


_CONTEXT = MessageVisibilityContext(
    context_id=ContextId("context-1"), committed_state=_EmptyCommittedState()
)

# What BaseHandle.tool_result_data() records for a returned Handle.
_SENT_MESSAGE_HANDLE = {
    "_is_handle": True,
    "handle_type": COMMUNICATION_MESSAGE_HANDLE_TYPE,
    "message_id": "message-1",
    "handle_states": {"reference": "present"},
}


def _message(*, plugin: str, payload: PluginToolResultPayload) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("send-result"),
            name=parse_message_name(f"plugin.{plugin}.tool_result"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:run"),
            ),
            at=OccurredAt(1.0),
        ),
        data=payload,
    )


def _success(tool_name: str, value: object) -> PluginToolResultPayload:
    return PluginToolResultPayload(
        operation_id=OperationId("op-1"),
        tool_name=tool_name,
        result=SyscallResult(value=value),
    )


def _failure(tool_name: str) -> PluginToolResultPayload:
    return PluginToolResultPayload(
        operation_id=OperationId("op-1"),
        tool_name=tool_name,
        error=SyscallError(
            category=SyscallErrorCategory.VALIDATION,
            code="not_a_member",
            developer=DeveloperDiagnostic(
                summary="The sender is not a member of this channel."
            ),
            agent_sentence="The sender is not a member of this channel.",
            details={},
        ),
    )


def test_a_successful_send_is_not_admitted() -> None:
    message = _message(
        plugin="primitives",
        payload=_success("user_channel_reply.reply", _SENT_MESSAGE_HANDLE),
    )

    assert admits_only_a_refused_or_failed_send(message, _CONTEXT) is False


def test_a_failed_send_is_admitted() -> None:
    message = _message(plugin="primitives", payload=_failure("channel.send"))

    assert admits_only_a_refused_or_failed_send(message, _CONTEXT) is True


@pytest.mark.parametrize(
    "value",
    [
        {"entries": []},
        None,
        {
            "_is_handle": True,
            "handle_type": "ConfirmationRequestHandle",
            "handle_states": {"reference": "present"},
        },
    ],
)
def test_a_successful_call_that_does_not_return_a_sent_message_is_admitted(
    value: object,
) -> None:
    message = _message(plugin="primitives", payload=_success("file.list", value))

    assert admits_only_a_refused_or_failed_send(message, _CONTEXT) is True


def _registration(plugin: str) -> MessagePresentationRegistration:
    target = parse_message_name(f"plugin.{plugin}.tool_result")
    return next(
        registration
        for registration in builtin_plugin_message_artifacts(plugin).presentations
        if registration.target == target
    )


@pytest.mark.parametrize("plugin", ["primitives", "im", "tool-context"])
def test_every_plugin_that_owns_a_send_applies_the_condition(plugin: str) -> None:
    """GTE-SEND-002: the predicate is applied through each owner's registration."""

    admit = _registration(plugin).visibility.admit
    assert admit is not None

    sent = _message(
        plugin=plugin, payload=_success("comms.session.send", _SENT_MESSAGE_HANDLE)
    )
    refused = _message(plugin=plugin, payload=_failure("comms.session.send"))

    assert admit.predicate(sent, _CONTEXT) is False
    assert admit.predicate(refused, _CONTEXT) is True


def test_every_registered_method_returning_a_sent_message_is_covered() -> None:
    """A future send-like method is covered by a registration carrying the
    condition, or this fails: the predicate is keyed on the returned Handle
    type, and every producer of it commits the Message its receipt reports."""

    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    snapshot = registry.build_tool_docs_snapshot()
    sending_methods = tuple(
        f"{handle.visible_prefix}.{method.name}"
        for handle in snapshot.handle_specs
        for method in handle.methods
        if method.return_handle_type == COMMUNICATION_MESSAGE_HANDLE_TYPE
    )
    assert sending_methods, "no registered method returns a sent message"

    for callable_name in sending_methods:
        owner = registry.resolve_visible_tool_result_owner(callable_name)
        assert owner is not None, callable_name
        admit = _registration(str(owner)).visibility.admit
        assert admit is not None, callable_name
        sent = _message(
            plugin=str(owner),
            payload=_success(callable_name, _SENT_MESSAGE_HANDLE),
        )
        assert admit.predicate(sent, _CONTEXT) is False, callable_name
