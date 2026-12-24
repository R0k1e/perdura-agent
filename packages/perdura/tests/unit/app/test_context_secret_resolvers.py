"""Context credential consumers use exact owner revisions from the real backend."""

from pathlib import Path

import pytest
from helpers.held_contexts import HeldContext, HeldContexts
from perdura.abi.plugin.security import OpaqueSecretRef, SecretNotBoundError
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
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.now import context_now
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import CommandId, ContextId, SecretName


def test_context_consumer_uses_selected_owner_revision_and_rejects_wrong_caller(
    tmp_path: Path,
) -> None:
    backend = SecretOperationBackend(LocalSecretBackend(tmp_path / "secrets.json"))
    binding = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT, owner_id="parent", name="credential"
    )
    command_id = CommandId("bind-parent")
    revision = backend.set(command_id, binding, "parent-test-value")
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
                    revision=revision,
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
    contexts = HeldContexts((HeldContext(parent), HeldContext(child)))
    factory = ConfiguredContextSecretResolvers(
        configuration, backend, SameRunSecretWrites(contexts.now_at_once, backend)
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
    backend = SecretOperationBackend(LocalSecretBackend(tmp_path / "secrets.json"))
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


def test_a_binding_rotates_in_place_and_a_recreated_one_is_not_substituted(
    tmp_path: Path,
) -> None:
    backend = SecretOperationBackend(LocalSecretBackend(tmp_path / "secrets.json"))
    name = SecretName("credential")
    key = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT, owner_id="root", name=str(name)
    )
    created = CommandId("bind")

    def bound(value: str, *, written_by: CommandId, lifetime: CommandId):
        return ContextRecord(
            context_id=ContextId("root"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Root",
            instructions="",
            declarations=ContextDeclarations(
                secret_bindings=(
                    InstanceSecretBinding(
                        binding_identity=derive_secret_binding_id(lifetime, name),
                        name=name,
                        revision=backend.set(written_by, key, value),
                    ),
                )
            ),
        )

    admitted = bound("first", written_by=created, lifetime=created)
    current = [admitted]
    resolver = ConfiguredContextSecretResolvers(
        resolve_context(ContextLineage(nodes=(admitted,))),
        backend,
        SameRunSecretWrites(
            lambda _owner: HeldContext(current[0]).ask(context_now), backend
        ),
    )(context_id=admitted.context_id, run_id=None)
    assert resolver.resolve(str(name)) == "first"
    current[0] = bound("second", written_by=CommandId("rotate"), lifetime=created)
    assert resolver.resolve(str(name)) == "second"
    recreated = CommandId("recreate")
    current[0] = bound("third", written_by=recreated, lifetime=recreated)
    with pytest.raises(SecretNotBoundError):
        resolver.resolve(str(name))
