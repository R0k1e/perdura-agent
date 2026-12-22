"""Context UI projection uses the canonical effective binding and registry."""

from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.ui import UiView
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_applications import project_context_applications
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    PluginName,
    PluginVersion,
)


async def test_inherited_ui_grant_names_the_viewed_context_and_exact_run(
    tmp_path: Path,
) -> None:
    package = builtin_plugin_package_snapshot()[0]
    assert package.content_digest is not None
    name = PluginName(package.manifest.name)
    version = PluginVersion(package.manifest.version)
    registry = PluginRegistry()
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=package.manifest,
            root=package.root,
            content=package.content,
            content_digest=package.content_digest,
            provided_surfaces=frozenset(),
        )
    )
    key = PluginInstanceKey(
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="root",
        name=name,
        plugin_version=version,
    )
    registry.register_ui(
        UiView(path="dashboard/index.html"),
        owner=key.registry_key,
        plugin_name=name,
        instance_key=key,
        plugin_root=tmp_path,
    )
    binding = PluginBinding(
        name=name,
        version=version,
        content_digest=package.content_digest,
        binding_message_id=MessageId("bound"),
    )
    root = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        instructions="",
        declarations=ContextDeclarations(plugin_bindings=(binding,)),
    )
    child = ContextRecord(
        context_id=ContextId("research"),
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        title="Research",
        instructions="Read",
    )
    configuration = resolve_context(ContextLineage(nodes=(root, child)))
    (application,) = project_context_applications(
        registry,
        bindings=registry,
        context_id=child.context_id,
        configuration=configuration,
        inference_id=InferenceAddress("run-1"),
    )
    assert application.context_id == child.context_id
    assert application.inference_id == InferenceAddress("run-1")
    assert application.bridge is not None
    grant = registry.resolve_plugin_port_binding(application.bridge.token)
    assert grant is not None
    assert grant.context_id == child.context_id
    assert grant.inference_id == InferenceAddress("run-1")
    assert grant.instance_key.owner_id == "root"
    assert grant.activation_message_id == binding.binding_message_id
    assert application.content_revision == int(str(package.content_digest)[:12], 16)

    disabled = child.model_copy(
        update={"declarations": ContextDeclarations(disabled_plugins=(name,))}
    )
    assert (
        project_context_applications(
            registry,
            bindings=registry,
            context_id=child.context_id,
            configuration=resolve_context(ContextLineage(nodes=(root, disabled))),
        )
        == ()
    )
    with pytest.raises(ValueError, match="another Context"):
        project_context_applications(
            registry,
            bindings=registry,
            context_id=ContextId("other"),
            configuration=configuration,
        )
