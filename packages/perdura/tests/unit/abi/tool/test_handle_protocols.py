from __future__ import annotations

import pytest
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.interaction_protocol import (
    INTERACTION_REQUEST_HANDLE_TYPES,
    InteractionIntent,
)
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    CancellableProtocol,
    HandleDisclosureTier,
    HandleSpec,
    InteractionEndpointProtocol,
    MessageEndpointProtocol,
    ObservableProtocol,
    SessionProtocol,
    ToolGist,
)
from perdura.abi.tool.visible_handles import (
    UserChannelHandle,
    UserChannelReplyHandle,
)
from perdura.plugins.builtin.im.session_handle import IMSessionHandle


def test_handle_spec_derives_protocol_methods_and_universal_state() -> None:
    contract = HandleSpec(
        handle_type="ExampleHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one example operation.",
        visible_prefix="example.operation",
        resource_type="example",
        identity_fields=("operation_id",),
        protocols=(
            AsyncResultProtocol(
                gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
            ),
            CancellableProtocol(operation="example.cancel"),
            ObservableProtocol(operation="example.observe", gist=ToolGist.VALUE),
        ),
    )

    assert tuple(method.name for method in contract.methods) == (
        "cancel",
        "observe",
        "state",
    )
    reader = contract.result_reader()
    assert reader is not None and reader.name == "__await__"
    assert reader.kernel_ops == frozenset(("operation.result.read",))


def test_session_protocol_declares_the_shared_close_contract() -> None:
    contract = HandleSpec(
        handle_type="ExampleSessionHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one example session.",
        visible_prefix="example.session",
        resource_type="example",
        identity_fields=("session_id",),
        protocols=(SessionProtocol(close_operation="example.close"),),
    )

    close = next(method for method in contract.methods if method.name == "close")

    assert close.kernel_ops == frozenset(("example.close",))


def test_handle_spec_rejects_duplicate_protocols() -> None:
    with pytest.raises(ValueError, match="duplicates protocol 'async_result'"):
        HandleSpec(
            handle_type="DuplicateHandle",
            tier=HandleDisclosureTier.CHAIN,
            description="Reject duplicate Protocol composition.",
            visible_prefix="example.duplicate",
            resource_type="example",
            identity_fields=("operation_id",),
            protocols=(
                AsyncResultProtocol(
                    gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
                ),
                AsyncResultProtocol(
                    gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
                ),
            ),
        )


def test_handle_spec_rejects_missing_protocol_identity() -> None:
    with pytest.raises(
        ValueError,
    ):
        HandleSpec(
            handle_type="InvalidHandle",
            tier=HandleDisclosureTier.CHAIN,
            description="Reject an invalid Protocol identity.",
            visible_prefix="example.invalid",
            resource_type="example",
            identity_fields=("value_id",),
            protocols=(
                AsyncResultProtocol(
                    gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
                ),
            ),
        )


def test_interaction_endpoint_protocol_owns_the_person_channel_methods() -> None:
    protocol = InteractionEndpointProtocol()

    assert tuple(method.name for method in protocol.methods()) == (
        "request_approval",
        "request_confirmation",
        "request_input",
        "request_secret",
        "request_choice",
        "request_choices",
    )
    assert [method.return_handle_type for method in protocol.methods()] == [
        INTERACTION_REQUEST_HANDLE_TYPES[intent] for intent in InteractionIntent
    ]


def test_every_person_channel_handle_asks_through_the_same_methods() -> None:
    """ENTRANCE-001: the three Handles share one set of interaction methods."""

    asking = {method.name for method in InteractionEndpointProtocol().methods()}

    for handle_type in (UserChannelHandle, UserChannelReplyHandle, IMSessionHandle):
        assert asking <= {method.name for method in handle_type.contract.methods}
        assert handle_type.request_approval is UserChannelHandle.request_approval


def test_serialized_handle_spec_carries_every_callable_method() -> None:
    """The wire payload states the whole method list, not the raw protocol fields.

    A consumer on the other side of a process boundary reads one list. It never
    reassembles the union from ``protocols`` and ``custom_methods``, so every
    method a caller can invoke — including the endpoint's thread reader and the
    universal state contract — has to be in the serialized payload.
    """

    contract = HandleSpec(
        handle_type="ExampleChannelHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Send and inspect persisted messages on one channel.",
        visible_prefix="example.channel",
        resource_type="communication",
        identity_fields=("channel_id",),
        protocols=(
            MessageEndpointProtocol(
                send_operation="communication.send",
                messages_operation="communication.messages",
                thread_operation="communication.channel.thread",
            ),
            InteractionEndpointProtocol(),
        ),
    )

    payload = contract.model_dump(mode="json")

    assert [method["name"] for method in payload["methods"]] == [
        "send",
        "messages",
        "thread",
        "request_approval",
        "request_confirmation",
        "request_input",
        "request_secret",
        "request_choice",
        "request_choices",
        "state",
    ]
    assert all(method["signature"] for method in payload["methods"])
    assert HandleSpec.model_validate(payload) == contract
