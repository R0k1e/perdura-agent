from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
    FormField,
    FormFieldKind,
    FormInteraction,
    FormKind,
    FormOption,
)
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.feishu.adapter import (
    FeiShuAdapter,
    build_approval_card,
    build_choice_card,
)
from perdura.primitive.identities import ContextId


def _button_values(card: dict[str, object]) -> list[dict[str, object]]:
    elements = card["elements"]
    assert isinstance(elements, list)
    action = next(
        item
        for item in elements
        if isinstance(item, dict) and item.get("tag") == "action"
    )
    buttons = action["actions"]
    assert isinstance(buttons, list)
    values: list[dict[str, object]] = []
    for button in buttons:
        if not isinstance(button, dict):
            continue
        value = button.get("value")
        if isinstance(value, dict):
            values.append(value)
    return values


def test_choice_card_carries_exact_request_message_id_and_typed_response() -> None:
    interaction = FormInteraction(
        form_kind=FormKind.CHOOSE_ONE,
        fields=(
            FormField(
                key="response",
                label="Question",
                field_kind=FormFieldKind.SINGLE_SELECT,
                options=(FormOption(value="prod", label="Production"),),
            ),
        ),
    )
    card = build_choice_card(
        interaction,
        request_message_id="message-123",
        chat_id="chat-1",
        platform="feishu",
        connection_name="team",
    )

    assert _button_values(card) == [
        {
            "action": "form_response",
            "chat_id": "chat-1",
            "platform": "feishu",
            "connection_name": "team",
            "request_message_id": "message-123",
            "response": {"intent": "choose_one", "selected_value": "prod"},
        }
    ]


def test_approval_card_carries_no_interaction_request_id() -> None:
    interaction = ApprovalInteraction(
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=FilesystemPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            namespace=FilesystemNamespace.HOST,
                            owner_context_id=None,
                            path="/fixture/report",
                        ),
                        level=PermissionLevel.READ_WRITE,
                    ),
                ),
                reason="test file write",
            ),
        ),
    )
    card = build_approval_card(
        interaction,
        request_message_id="message-456",
        chat_id="chat-1",
        platform="feishu",
        connection_name="team",
    )

    values = _button_values(card)
    assert [value["request_message_id"] for value in values] == [
        "message-456",
        "message-456",
        "message-456",
    ]
    assert [value["response"] for value in values] == [
        {"intent": "approval", "decision": "approve"},
        {"intent": "approval", "decision": "always"},
        {"intent": "approval", "decision": "deny"},
    ]
    assert all("request_id" not in value for value in values)


@pytest.mark.asyncio
async def test_approval_send_returns_real_provider_message_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app-id",
        app_secret="app-secret",  # pragma: allowlist secret
        queue_config=IngressQueuesConfig().feishu,
    )
    transport = ScriptedFeishuTransport(monkeypatch)
    monkeypatch.setattr(
        "perdura.plugins.builtin.feishu.adapter.fetch_bot_identity",
        transport.bot_identity,
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.feishu.adapter.load_websocket_client_module",
        lambda: transport.module,
    )
    await adapter.connect()
    try:
        result = await adapter.send_interaction(
            "chat-1",
            "message-1",
            ApprovalInteraction(
                permissions=(
                    PermissionRequest(
                        requirements=(
                            PermissionRequirement(
                                object=FilesystemPermissionObject(
                                    instance_id=LOCAL_INSTANCE_ID,
                                    namespace=FilesystemNamespace.HOST,
                                    owner_context_id=None,
                                    path="/fixture/report",
                                ),
                                level=PermissionLevel.READ_WRITE,
                            ),
                        ),
                        reason="test file write",
                    ),
                ),
            ),
        )

        assert result.message_ref.message_id == "provider-1"

    finally:
        transport.close()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_unsupported_form_fails_closed_without_text_reference_fallback() -> None:
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app-id",
        app_secret="app-secret",  # pragma: allowlist secret
        queue_config=IngressQueuesConfig().feishu,
    )
    adapter.send = AsyncMock()
    interaction = FormInteraction(
        form_kind=FormKind.SECRET,
        fields=(
            FormField(
                key="token",
                label="Token",
                field_kind=FormFieldKind.SECRET,
            ),
        ),
    )

    with pytest.raises(ValueError, match="no semantics-preserving native renderer"):
        await adapter.send_interaction("chat-1", "message-1", interaction)


def test_every_choice_card_carries_its_options_and_a_text_form() -> None:
    interaction = FormInteraction(
        form_kind=FormKind.CHOOSE_ONE,
        fields=(
            FormField(
                key="response",
                label="Drink",
                field_kind=FormFieldKind.SINGLE_SELECT,
                options=(FormOption(value="tea", label="Tea"),),
            ),
        ),
    )

    card = build_choice_card(
        interaction,
        request_message_id="message-custom",
        chat_id="chat-1",
        platform="feishu",
        connection_name="team",
    )

    assert _button_values(card)[0]["response"] == {
        "intent": "choose_one",
        "selected_value": "tea",
    }
    elements = card["elements"]
    assert isinstance(elements, list)
    forms = [
        element
        for element in elements
        if isinstance(element, dict) and element.get("tag") == "form"
    ]
    assert len(forms) == 1
    custom_form_elements = forms[0]["elements"]
    assert isinstance(custom_form_elements, list)
    custom_input, submit = custom_form_elements
    assert custom_input["tag"] == "input"
    assert custom_input["name"] == "custom_text"
    assert submit["action_type"] == "form_submit"
    assert submit["value"]["request_message_id"] == "message-custom"
    assert submit["value"]["response"] == {"intent": "choose_one"}


def test_a_multiple_choice_is_still_not_rendered_on_feishu() -> None:
    adapter = FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app-id",
        app_secret="app-secret",  # pragma: allowlist secret
        queue_config=IngressQueuesConfig().feishu,
    )
    interaction = FormInteraction(
        form_kind=FormKind.CHOOSE_MANY,
        fields=(
            FormField(
                key="response",
                label="Drinks",
                field_kind=FormFieldKind.MULTI_SELECT,
                options=(
                    FormOption(value="tea", label="Tea"),
                    FormOption(value="coffee", label="Coffee"),
                ),
            ),
        ),
    )

    with pytest.raises(ValueError):
        adapter.require_interaction_supported(interaction)


def test_blocked_rule_card_separates_explicit_change_from_keep_blocked():
    target = FilesystemPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/fixture/report",
    )
    block = AuthorizationBlock(
        rule_id="blocked-rule",
        writer_context_id=ContextId("ancestor"),
        writer_revision=4,
        object=target,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        broader=True,
        requesting_context_id=ContextId("requester"),
    )
    interaction = ApprovalInteraction(blocks=(block,))
    kwargs = dict(
        request_message_id="request",
        chat_id="chat-1",
        platform="feishu",
        connection_name="main",
    )
    [change, keep] = _button_values(build_approval_card(interaction, **kwargs))
    assert change["request_message_id"] == "request"
    assert change["review_shown_rules"] is True
    assert change["response"] == {"intent": "approval", "decision": "always"}
    assert keep["response"] == {
        "intent": "approval",
        "decision": "deny",
        "termination": "keep_blocked",
    }
    stopped = build_approval_card(
        interaction.model_copy(update={"waits_for_decision": False}), **kwargs
    )
    assert all(element.get("tag") != "action" for element in stopped["elements"])
