from __future__ import annotations

from hashlib import sha256

import pytest
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    MessageGuideContribution,
)
from perdura.abi.plugin.ownership import (
    PluginBinding,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.primitive.identities import (
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)

_TARGET = parse_message_name("communication.message.posted")


def _contribute(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    del message, context
    return ("Use the plugin workflow.",)


def _binding(*, version: str = "1.0.0") -> PluginBinding:
    return PluginBinding(
        name=PluginName("plugin"),
        version=PluginVersion(version),
        content_digest=PluginContentDigest(sha256(b"guide fixture").hexdigest()),
        binding_message_id=MessageId(f"plugin-binding-{version}"),
    )


def test_message_guide_registration_rejects_async_contributors() -> None:
    async def contribute(
        message: Message,
        context: AgentViewContext,
    ) -> tuple[str, ...]:
        del message, context
        return ("invalid",)

    registry = PluginRegistry()
    with pytest.raises(ValueError, match="requires a synchronous callable"):
        registry.register_message_guide_contribution(
            MessageGuideContribution(
                target=_TARGET,
                contributor_id="async",
                contributor=contribute,
                injection_rule="Runs when this Message is projected to the Agent; adds test guidance.",
            ),
            owner="plugin",
        )
