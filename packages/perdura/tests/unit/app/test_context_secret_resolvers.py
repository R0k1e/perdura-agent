"""Context credential consumers use exact owner revisions from the real backend."""

from pathlib import Path

import pytest
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.context_secrets import (
    ConfiguredContextSecretResolvers,
    SameRunSecretWrites,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import CommandId, ContextId, SecretName


def test_context_consumer_uses_selected_owner_revision_and_rejects_wrong_caller(
    tmp_path: Path,
) -> None:
    backend = SecretOperationBackend(
        tmp_path / "receipts.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    binding = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT, owner_id="parent", name="credential"
    )
    command_id = CommandId("bind-parent")
    receipt = backend.set(command_id, binding, "parent-test-value")
    assert receipt.revision is not None
    backend.mark_committed(command_id)
    parent = ContextRecord(
        context_id=ContextId("parent"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        declarations=ContextDeclarations(
            secret_bindings=(
                InstanceSecretBinding(
                    binding_identity=derive_secret_binding_id(
                        command_id,
                        SecretName("credential"),
                    ),
                    name=SecretName("credential"),
                    revision=receipt.revision,
                ),
            )
        ),
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=parent.context_id,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
    )
    configuration = resolve_context(ContextLineage(nodes=(parent, child)))
    states = {
        record.context_id: ContextState(
            record=record,
        )
        for record in (parent, child)
    }
    factory = ConfiguredContextSecretResolvers(
        configuration, backend, SameRunSecretWrites(states.__getitem__, backend)
    )
    resolver = factory(context_id=child.context_id, run_id=None)
    assert (
        resolver.resolve_allowed(
            OpaqueSecretRef(name="credential"), sink="mcp.connect.env"
        ).value
        == "parent-test-value"
    )
    with pytest.raises(ValueError, match="does not own"):
        factory(context_id=parent.context_id, run_id=None)
    child_binding = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT, owner_id="child", name="credential"
    )
    backend.set(CommandId("unselected-child"), child_binding, "child-test-value")
    assert resolver.resolve("credential") == "parent-test-value"


def test_context_consumer_never_uses_instance_binding_for_missing_context_secret(
    tmp_path: Path,
) -> None:
    backend = SecretOperationBackend(
        tmp_path / "receipts.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    backend.set(
        CommandId("instance-binding"),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE,
            owner_id=str(LOCAL_INSTANCE_ID),
            name="credential",
        ),
        "instance-test-value",
    )
    root = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        instructions="",
    )
    factory = ConfiguredContextSecretResolvers(
        resolve_context(ContextLineage(nodes=(root,))), backend
    )
    resolver = factory(context_id=root.context_id, run_id=None)
    with pytest.raises(ValueError, match="no committed"):
        resolver.resolve_allowed(
            OpaqueSecretRef(name="credential"), sink="im.credential"
        )
