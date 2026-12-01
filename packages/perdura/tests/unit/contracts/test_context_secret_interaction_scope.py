"""Secret cards preserve Context-only persistence and explicit rejection."""

import pytest
from perdura.abi.plugin.interaction_protocol import CollectSecretResponse
from perdura.contracts.dashboard.interactions import DashboardSecretInteractionReply
from pydantic import ValidationError


def test_secret_rejection_has_no_binding_or_durable_scope():
    response = CollectSecretResponse.model_validate(
        {"intent": "collect_secret", "rejected": True, "answers": [], "scope": None}
    )
    assert response.rejected
    assert response.scope is None


def test_secret_card_refuses_instance_scope():
    with pytest.raises(ValidationError):
        CollectSecretResponse.model_validate(
            {
                "intent": "collect_secret",
                "answers": [
                    {
                        "field_key": "token",
                        "secret_name": "token",
                        "secret_revision": "opaque",
                    }
                ],
                "scope": "instance",
            }
        )


def test_dashboard_secret_reply_requires_context_scope_when_accepted():
    with pytest.raises(ValidationError, match="scope must be CONTEXT when accepted"):
        DashboardSecretInteractionReply.model_validate(
            {
                "channel_id": "channel-1",
                "reply_to_message_id": "message-1",
                "answers": [{"field_key": "token", "value": "secret-value"}],
            }
        )
