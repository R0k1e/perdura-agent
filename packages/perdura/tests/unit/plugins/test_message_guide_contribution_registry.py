from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pytest
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    MessageGuideContribution,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.primitive.identities import (
    ContextId,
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


def test_context_scoped_guide_is_effective_only_for_its_exact_binding(
    tmp_path: Path,
) -> None:
    registry = PluginRegistry()
    instance_key = PluginInstanceKey(
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="context-1",
        name="plugin",
        plugin_version="1.0.0",
    )
    registry.register_message_guide_contribution(
        MessageGuideContribution(
            target=_TARGET,
            contributor_id="request-ui",
            contributor=_contribute,
            injection_rule="Runs when this Message is projected to the Agent; adds test guidance.",
        ),
        owner=instance_key.registry_key,
        instance_key=instance_key,
    )
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "plugin",
            "version": "1.0.0",
            "description": "Guide fixture.",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=manifest,
            root=tmp_path,
            content=b"guide fixture",
            content_digest=_binding().content_digest,
            provided_surfaces=frozenset({PluginSurface.MESSAGE_GUIDE}),
        )
    )
    owner = ContextRecord(
        context_id=ContextId("context-1"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Owner",
        instructions="Work",
        declarations=ContextDeclarations(plugin_bindings=(_binding(),)),
    )
    selected = resolve_context(ContextLineage(nodes=(owner,)))
    unrelated = ContextRecord(
        context_id=ContextId("context-2"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Other",
        instructions="Work",
    )
    assert registry.excluded_message_guide_owners(configuration=selected) == frozenset()
    assert registry.excluded_message_guide_owners(
        configuration=resolve_context(ContextLineage(nodes=(unrelated,)))
    ) == frozenset({instance_key.registry_key})

    registry.unregister_owner(instance_key.registry_key)

    assert registry.resolve_message_guide_contributions(_TARGET) == ()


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
