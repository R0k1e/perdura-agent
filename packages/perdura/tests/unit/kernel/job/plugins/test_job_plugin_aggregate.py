"""Plugin resolution follows Context declarations and exact lineage."""

from __future__ import annotations

import pytest
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)


def _binding(version: str, message_id: str) -> PluginBinding:
    return PluginBinding(
        name=PluginName("research"),
        version=PluginVersion(version),
        content_digest=PluginContentDigest(f"{version[-1]}" * 64),
        binding_message_id=MessageId(message_id),
    )


def _node(
    identity: str,
    parent: str | None,
    *,
    revision: int = 0,
    declarations: ContextDeclarations | None = None,
) -> ContextRecord:
    if declarations is None:
        declarations = ContextDeclarations()
    return ContextRecord(
        context_id=ContextId(identity),
        parent_context_id=None if parent is None else ContextId(parent),
        layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
        title=identity,
        instructions="Preserve useful work",
        revision=revision,
        declarations=declarations,
    )


def test_nearest_context_binding_wins_and_release_restores_inheritance():
    parent_binding = _binding("1.0.0", "parent-binding")
    child_binding = _binding("2.0.0", "child-binding")
    parent = _node(
        "parent",
        None,
        revision=3,
        declarations=ContextDeclarations(plugin_bindings=(parent_binding,)),
    )
    child_override = _node(
        "child",
        "parent",
        revision=4,
        declarations=ContextDeclarations(plugin_bindings=(child_binding,)),
    )

    selected = resolve_context(ContextLineage(nodes=(parent, child_override))).plugins[
        0
    ]
    released_child = _node("child", "parent", revision=5)
    inherited = resolve_context(ContextLineage(nodes=(parent, released_child))).plugins[
        0
    ]

    assert selected.binding == child_binding
    assert selected.origin == ContextRevision(context_id=ContextId("child"), revision=4)
    assert inherited.binding == parent_binding
    assert inherited.origin == ContextRevision(
        context_id=ContextId("parent"), revision=3
    )


def test_context_disable_masks_only_its_inherited_plugin_binding():
    parent_binding = _binding("1.0.0", "parent-binding")
    parent = _node(
        "parent",
        None,
        declarations=ContextDeclarations(plugin_bindings=(parent_binding,)),
    )
    disabled_child = _node(
        "child",
        "parent",
        revision=2,
        declarations=ContextDeclarations(disabled_plugins=(parent_binding.name,)),
    )
    sibling = _node("sibling", "parent")

    child_plugin = resolve_context(
        ContextLineage(nodes=(parent, disabled_child))
    ).plugins[0]
    sibling_plugin = resolve_context(ContextLineage(nodes=(parent, sibling))).plugins[0]

    assert child_plugin.binding is None
    assert child_plugin.origin == ContextRevision(
        context_id=ContextId("child"), revision=2
    )
    assert sibling_plugin.binding == parent_binding
    assert sibling_plugin.origin.context_id == parent.context_id


def test_context_declarations_reject_a_plugin_that_is_both_bound_and_disabled():
    binding = _binding("1.0.0", "bound")

    with pytest.raises(ValueError, match="both bound and disabled"):
        ContextDeclarations(
            plugin_bindings=(binding,), disabled_plugins=(binding.name,)
        )


def test_plugin_configuration_keeps_the_exact_context_revision_and_package_digest():
    digest = PluginContentDigest("a" * 64)
    parent_configuration = ContextPluginConfiguration(
        name=PluginName("research"),
        config=ValidatedPluginConfig(content_digest=digest, values={"region": "eu"}),
        configuration_message_id=MessageId("parent-configuration"),
    )
    child_configuration = ContextPluginConfiguration(
        name=PluginName("research"),
        config=ValidatedPluginConfig(content_digest=digest, values={"region": "us"}),
        configuration_message_id=MessageId("child-configuration"),
    )
    parent = _node(
        "parent",
        None,
        revision=1,
        declarations=ContextDeclarations(plugin_configurations=(parent_configuration,)),
    )
    child = _node(
        "child",
        "parent",
        revision=2,
        declarations=ContextDeclarations(plugin_configurations=(child_configuration,)),
    )

    resolved = resolve_context(ContextLineage(nodes=(parent, child)))

    assert tuple(scope.origin for scope in resolved.configuration_scopes) == (
        ContextRevision(context_id=parent.context_id, revision=1),
        ContextRevision(context_id=child.context_id, revision=2),
    )
    assert resolved.configuration_scopes[0].configurations == (parent_configuration,)
    assert resolved.configuration_scopes[1].configurations == (child_configuration,)
    assert all(
        scope.configurations[0].config.content_digest == digest
        for scope in resolved.configuration_scopes
    )
