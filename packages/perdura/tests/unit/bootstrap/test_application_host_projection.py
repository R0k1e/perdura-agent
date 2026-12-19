"""The host resolves Context declarations without widening their ownership."""

from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    SecretName,
    SecretRevision,
)


def _context(
    name: str,
    *,
    parent: ContextRecord | None = None,
    declarations: ContextDeclarations | None = None,
) -> ContextRecord:
    return ContextRecord(
        context_id=ContextId(name),
        parent_context_id=None if parent is None else parent.context_id,
        layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
        title=name,
        instructions="",
        declarations=(ContextDeclarations() if declarations is None else declarations),
    )


def _binding(name: str) -> PluginBinding:
    return PluginBinding(
        name=PluginName(name),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=f"bound-{name}",
    )


def test_context_plugin_binding_inherits_until_a_child_explicitly_disables_it() -> None:
    binding = _binding("tool-file")
    root = _context(
        "root", declarations=ContextDeclarations(plugin_bindings=(binding,))
    )
    inherited = _context("inherited", parent=root)
    disabled = _context(
        "disabled",
        parent=inherited,
        declarations=ContextDeclarations(disabled_plugins=(binding.name,)),
    )

    inherited_plugin = resolve_context(ContextLineage(nodes=(root, inherited))).plugins[
        0
    ]
    disabled_plugin = resolve_context(
        ContextLineage(nodes=(root, inherited, disabled))
    ).plugins[0]

    assert inherited_plugin.binding == binding
    assert inherited_plugin.origin.context_id == root.context_id
    assert disabled_plugin.binding is None
    assert disabled_plugin.origin.context_id == disabled.context_id


def test_context_secret_projection_contains_only_the_opaque_binding() -> None:
    context = _context(
        "secret-owner",
        declarations=ContextDeclarations(
            secret_bindings=(
                InstanceSecretBinding(
                    binding_identity=derive_secret_binding_id(
                        CommandId(
                            "snapshot-fixture:test_application_host_projection.py"
                        ),
                        SecretName("alpha_token"),
                    ),
                    name=SecretName("alpha_token"),
                    revision=SecretRevision("rev-1"),
                ),
            ),
            disabled_secrets=(SecretName("beta_token"),),
        ),
    )

    resolved = resolve_context(ContextLineage(nodes=(context,)))
    by_name = {str(item.name): item for item in resolved.secrets}

    assert set(by_name) == {"alpha_token", "beta_token"}
    assert by_name["alpha_token"].binding == InstanceSecretBinding(
        binding_identity=derive_secret_binding_id(
            CommandId("snapshot-fixture:test_application_host_projection.py"),
            SecretName("alpha_token"),
        ),
        name=SecretName("alpha_token"),
        revision=SecretRevision("rev-1"),
    )
    assert by_name["beta_token"].binding is None
