"""Predispatch redaction masks caller literals without materializing references."""

import pytest
from helpers.run_canonical_code import canonical_source_executor
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import CommandId, SecretName


@pytest.mark.parametrize(
    "arguments, expected",
    [
        ({"command": ["printf", "$MODE"], "env": {"MODE": "production"}}, ()),
        (
            {"command": ["printf", "$API_KEY"], "env": {"API_KEY": "sk-plaintext"}},
            (),
        ),
        (
            {"secret_args": {"anything": "opaque-plaintext"}},
            (("opaque-plaintext", "<secret:agent-input>"),),
        ),
        (
            {
                "secret_args": {
                    "nested": ["short", {"value": "longer-secret"}],
                    "empty": "",
                }
            },
            (
                ("longer-secret", "<secret:agent-input>"),
                ("short", "<secret:agent-input>"),
            ),
        ),
    ],
)
def test_plaintext_redaction_uses_only_the_secret_container(
    tmp_path, arguments, expected
):
    executor, _ports = canonical_source_executor(tmp_path, ("pass",))
    assert executor.secret_replacements(arguments) == expected


def _commit(backend, owner_kind, owner_id, command, value):
    command_id = CommandId(command)
    prepared = backend.set(
        command_id,
        SecretBindingKey(owner_kind=owner_kind, owner_id=owner_id, name="credential"),
        value,
    )
    assert prepared.revision is not None
    backend.mark_committed(command_id)
    return prepared.revision


def test_opaque_redaction_never_reads_a_bound_value_or_an_old_revision(
    tmp_path, monkeypatch
):
    executor, ports = canonical_source_executor(tmp_path, ("pass",))
    backend = executor.secret_backend
    revision = _commit(
        backend,
        SecretBindingOwnerKind.CONTEXT,
        executor.context_id,
        "original",
        "selected-plaintext",
    )
    record = ports.state.record.model_copy(
        update={
            "declarations": ContextDeclarations(
                secret_bindings=(
                    InstanceSecretBinding(
                        binding_identity=derive_secret_binding_id(
                            CommandId(
                                "snapshot-fixture:test_run_secret_replacements.py"
                            ),
                            SecretName("credential"),
                        ),
                        name=SecretName("credential"),
                        revision=revision,
                    ),
                )
            )
        }
    )
    configuration = resolve_context(ContextLineage(nodes=(record,)))
    run = run_by_id(ports.state, executor.run_id).model_copy(
        update={"configuration": configuration}
    )
    ports.state = ports.state.model_copy(update={"runs": (run,)})
    arguments = {
        "env": {"MODE": OpaqueSecretRef(name="credential").model_dump(mode="json")}
    }
    reads = []

    def refuse_read(*args):
        reads.append(args)
        raise AssertionError("Diagnostic redaction must not read a secret value")

    monkeypatch.setattr(backend, "resolve", refuse_read)
    assert executor.secret_replacements(arguments) == ()
    ports.state = ports.state.model_copy(
        update={
            "record": record.model_copy(update={"declarations": ContextDeclarations()})
        }
    )
    assert executor.secret_replacements(arguments) == ()
    _commit(
        backend,
        SecretBindingOwnerKind.CONTEXT,
        executor.context_id,
        "later",
        "new-plaintext",
    )
    _commit(
        backend,
        SecretBindingOwnerKind.INSTANCE,
        str(LOCAL_INSTANCE_ID),
        "instance",
        "instance-plaintext",
    )
    assert executor.secret_replacements(arguments) == ()
    assert reads == []


@pytest.mark.parametrize(
    "owner_kind, owner_id",
    [
        (SecretBindingOwnerKind.CONTEXT, "foreign"),
        (SecretBindingOwnerKind.INSTANCE, str(LOCAL_INSTANCE_ID)),
    ],
)
def test_opaque_redaction_never_falls_back_to_a_foreign_scope(
    tmp_path, owner_kind, owner_id
):
    executor, _ports = canonical_source_executor(tmp_path, ("pass",))
    _commit(
        executor.secret_backend, owner_kind, owner_id, "foreign", "foreign-plaintext"
    )
    assert (
        executor.secret_replacements(
            {
                "env": {
                    "MODE": OpaqueSecretRef(name="credential").model_dump(mode="json")
                }
            }
        )
        == ()
    )
