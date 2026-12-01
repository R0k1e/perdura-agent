"""Context-bound secret visibility, resolution, and durable redaction."""

from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.secret_operations import (
    RunSecretNameResolver,
    SecretBindingKey,
    SecretBindingOwnerKind,
    effective_secret_bindings,
    resolve_context_secrets,
    resolve_required_context_secret,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    EndpointId,
    InstanceId,
    OperationId,
    RunId,
    SecretName,
    SecretRevision,
)
from perdura.primitive.text_redaction import redact_exact_json

_SECRET = "API_KEY"  # pragma: allowlist secret
_SECRET_VALUE = "plaintext-never-recorded"  # pragma: allowlist secret


def _binding(
    owner_id: str, name: str = _SECRET, revision: str = "rev-secret"
) -> InstanceSecretBinding:
    return InstanceSecretBinding(
        binding_identity=derive_secret_binding_id(
            CommandId("snapshot-fixture:test_tool_secret_resolution.py"),
            SecretName(name),
        ),
        name=SecretName(name),
        revision=SecretRevision(revision),
    )


def _configuration(
    *,
    root_bindings: tuple[InstanceSecretBinding, ...] = (),
    leaf_bindings: tuple[InstanceSecretBinding, ...] = (),
    leaf_disabled: tuple[str, ...] = (),
):
    root_id, leaf_id = ContextId("root"), ContextId("leaf")
    root = ContextRecord(
        context_id=root_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        goal="Test secret ancestry",
        declarations=ContextDeclarations(secret_bindings=root_bindings),
    )
    leaf = ContextRecord(
        context_id=leaf_id,
        parent_context_id=root_id,
        layer=AgentRole.PERSONAL if root_id is None else AgentRole.WORKSPACE,
        title="Leaf",
        goal="Test secret ancestry",
        declarations=ContextDeclarations(
            secret_bindings=leaf_bindings,
            disabled_secrets=tuple(SecretName(name) for name in leaf_disabled),
        ),
    )
    lineage = ContextLineage(nodes=(root, leaf))
    return resolve_context(lineage), lineage


def _activation(configuration, lineage: ContextLineage) -> RunActivation:
    context_id = configuration.lineage[-1].context_id
    run = RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=context_id,
            run_id=RunId("run-secret"),
            operation_id=OperationId("secret-list"),
        ),
        responsible_endpoint_id=EndpointId("context:leaf"),
        driver=LlmDriverSpec(
            kind=DriverKind.LLM, model_id=None, description="Read visible names"
        ),
        configuration=configuration,
        system_recovery_ceiling=3,
    )
    return RunActivation(
        file_policy=CurrentFilePolicy(
            instance_id=InstanceId("secret-resolution-fixture"),
            context_id=lineage.nodes[-1].context_id,
            goal_epoch=lineage.nodes[-1].permission_goal_epoch,
            lineage=lineage,
        ),
        goal_signature=ContextGoalSignature(),
        run=run,
        attempt=AttemptOrdinal(1),
        settings=ExecutionSettings(),
    )


def _operation_backend(tmp_path: Path) -> SecretOperationBackend:
    return SecretOperationBackend(
        tmp_path / "receipts" / "secret_operations.json",
        LocalSecretBackend(tmp_path / "secrets" / "secrets.json"),
    )


def _context_binding(context_id: str, name: str = _SECRET) -> SecretBindingKey:
    return SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT,
        owner_id=context_id,
        name=name,
    )


def _require_revision(revision: SecretRevision | None) -> SecretRevision:
    if revision is None:
        raise ValueError("secret operation receipt must carry a revision")
    return revision


def test_run_secret_names_come_from_the_frozen_effective_context_configuration() -> (
    None
):
    configuration, lineage = _configuration(
        root_bindings=(
            _binding("root", "parent_key"),
            _binding("root", "shared_key"),
            _binding("root", "hidden_key"),
        ),
        leaf_bindings=(_binding("leaf", "shared_key"),),
        leaf_disabled=("hidden_key",),
    )

    scopes = RunSecretNameResolver()(activation=_activation(configuration, lineage))

    assert scopes == {
        "parent_key": OwnerScopeKind.CONTEXT,
        "shared_key": OwnerScopeKind.CONTEXT,
    }
    assert all("revision" not in name for name in scopes)


def test_nearer_context_secret_binding_owns_the_exact_stored_revision(
    tmp_path: Path,
) -> None:
    backend = _operation_backend(tmp_path)
    root_receipt = backend.set(
        CommandId("cmd-root"), _context_binding("root"), "root-value"
    )
    leaf_receipt = backend.set(
        CommandId("cmd-leaf"), _context_binding("leaf"), "leaf-value"
    )
    backend.mark_committed(CommandId("cmd-root"))
    backend.mark_committed(CommandId("cmd-leaf"))
    configuration, lineage = _configuration(
        root_bindings=(_binding("root", revision=str(root_receipt.revision)),),
        leaf_bindings=(_binding("leaf", revision=str(leaf_receipt.revision)),),
    )

    selected = effective_secret_bindings(configuration)[_SECRET]
    resolved = resolve_context_secrets(
        backend=backend,
        configuration=configuration,
        names=frozenset({_SECRET}),
    )

    assert selected[0].owner_id == "leaf"
    assert selected[1] == _require_revision(leaf_receipt.revision)
    assert resolved == {_SECRET: "leaf-value"}  # pragma: allowlist secret


def test_nearer_context_disablement_does_not_fall_through_to_an_ancestor(
    tmp_path: Path,
) -> None:
    backend = _operation_backend(tmp_path)
    receipt = backend.set(
        CommandId("cmd-disabled"), _context_binding("root"), "root-value"
    )
    backend.mark_committed(CommandId("cmd-disabled"))
    configuration, lineage = _configuration(
        root_bindings=(_binding("root", revision=str(receipt.revision)),),
        leaf_disabled=(_SECRET,),
    )

    assert effective_secret_bindings(configuration) == {}
    assert (
        resolve_context_secrets(
            backend=backend,
            configuration=configuration,
            names=frozenset({_SECRET}),
        )
        == {}
    )
    with pytest.raises(ValueError, match="no effective Context binding"):
        resolve_required_context_secret(
            backend=backend, configuration=configuration, name=_SECRET
        )


def test_opaque_secret_reference_remains_serializable() -> None:
    resolver = SecretResolver(
        resolve_instance_secret={_SECRET: "hunter2"}.get  # pragma: allowlist secret
    )
    reference = OpaqueSecretRef(name=_SECRET)

    serialized = reference.model_dump(mode="json")
    restored = OpaqueSecretRef.model_validate(serialized)

    _value_to_redact_1 = "hunter2"
    assert _value_to_redact_1 not in repr(serialized)
    assert restored == reference
    assert resolver.resolve_secret_arg(serialized) == "hunter2"


def test_secret_registration_persists_to_the_authorized_backend(
    tmp_path: Path,
) -> None:
    receipt_path = tmp_path / "receipts" / "secret_operations.json"
    secrets_path = tmp_path / "secrets" / "secrets.json"
    binding = _context_binding("leaf")
    backend = SecretOperationBackend(receipt_path, LocalSecretBackend(secrets_path))
    receipt = backend.set(
        CommandId("cmd-persist"),
        binding,
        "persisted-value",  # pragma: allowlist secret
    )
    backend.mark_committed(CommandId("cmd-persist"))

    reopened = SecretOperationBackend(receipt_path, LocalSecretBackend(secrets_path))

    assert (
        reopened.resolve(binding, _require_revision(receipt.revision))
        == "persisted-value"
    )


def test_committed_tool_results_contain_no_plaintext_secret() -> None:
    redacted = redact_exact_json(
        {
            "ok": True,
            "headers": {"Authorization": f"Bearer {_SECRET_VALUE}"},
            "trace": [_SECRET_VALUE],
        },
        ((_SECRET_VALUE, f"<secret:{_SECRET}>"),),
    )

    assert redacted == {
        "ok": True,
        "headers": {"Authorization": f"Bearer <secret:{_SECRET}>"},
        "trace": [f"<secret:{_SECRET}>"],
    }


def test_runtime_records_contain_no_plaintext_secret(tmp_path: Path) -> None:
    receipt_path = tmp_path / "receipts" / "secret_operations.json"
    backend = SecretOperationBackend(
        receipt_path, LocalSecretBackend(tmp_path / "secrets" / "secrets.json")
    )
    binding = _context_binding("leaf")

    receipt = backend.set(CommandId("cmd-record"), binding, _SECRET_VALUE)
    backend.mark_committed(CommandId("cmd-record"))

    stored = receipt_path.read_text(encoding="utf-8")
    assert _SECRET_VALUE not in stored
    assert _SECRET_VALUE not in repr(receipt.model_dump(mode="json"))
