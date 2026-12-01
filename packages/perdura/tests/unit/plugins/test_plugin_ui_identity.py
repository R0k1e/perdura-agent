"""Plugin UI identity remains semantic across owner-scoped activation."""

from __future__ import annotations

from pathlib import Path

from helpers.plugin_documents import install_test_document
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.declarations import PluginUiSurfaceDeclaration
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginInstanceKey
from perdura.abi.plugin.ui import UiView
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.primitive.identities import PluginContentDigest


def test_owner_scoped_ui_registration_preserves_semantic_plugin_name(
    tmp_path: Path,
) -> None:
    registry = PluginRegistry()
    instance_key = PluginInstanceKey(
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="context-ui-identity",
        name="semantic-plugin",
        plugin_version="1.0.0",
    )
    context = PluginContext(
        plugin_name="runtime",
        egress=host_configured_egress,
        instance_key=instance_key,
        registry=registry,
    )

    install_test_document(
        context,
        PluginDeclarationDocument(
            content_digest=PluginContentDigest("a" * 64),
            ui=(
                PluginUiSurfaceDeclaration(
                    view=UiView(
                        path="dashboard/index.html",
                    )
                ),
            ),
        ),
        root=tmp_path,
    )

    registrations = registry.list_plugin_ui_contributions()
    assert len(registrations) == 1
    assert registrations[0].plugin_name == "semantic-plugin"
    assert registrations[0].instance_key == instance_key
