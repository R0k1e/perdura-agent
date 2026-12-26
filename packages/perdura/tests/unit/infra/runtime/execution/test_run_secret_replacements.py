"""Predispatch redaction masks caller literals without materializing references."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.code_call_operations import CodeCallContext, open_code_call_context
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import CommandId, SecretName


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


async def _executor(context: CodeCallContext):
    call = await context.records_call("process.start", phase=OperationPhase.EXECUTING)
    return context.executor(call)


@pytest.mark.anyio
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
async def test_plaintext_redaction_uses_only_the_secret_container(
    context, arguments, expected
):
    executor = await _executor(context)
    assert executor.secret_replacements(arguments) == expected


@pytest.mark.anyio
async def test_a_literal_in_a_parameter_the_tool_declares_secret_is_masked(
    context: CodeCallContext,
) -> None:
    call = await context.records_call("mail.connect", phase=OperationPhase.EXECUTING)
    executor = context.executor(call, secret_parameters=("login",))

    assert executor.secret_replacements(
        {"login": "typed-by-hand", "host": "mail.example.com"}
    ) == (("typed-by-hand", "<secret:agent-input>"),)


def _commit(backend, owner_kind, owner_id, command, value):
    command_id = CommandId(command)
    return backend.set(
        command_id,
        SecretBindingKey(owner_kind=owner_kind, owner_id=owner_id, name="credential"),
        value,
    )


@pytest.mark.anyio
async def test_opaque_redaction_never_reads_a_bound_value_or_an_old_revision(
    context, monkeypatch
):
    executor = await _executor(context)
    backend = executor.secrets.backend
    revision = _commit(
        backend,
        SecretBindingOwnerKind.CONTEXT,
        executor.call.context_id,
        "original",
        "selected-plaintext",
    )
    binding = InstanceSecretBinding(
        binding_identity=derive_secret_binding_id(
            CommandId("snapshot-fixture:test_run_secret_replacements.py"),
            SecretName("credential"),
        ),
        name=SecretName("credential"),
        revision=revision,
    )
    await context.held.store.step(lambda tx: tx.put(binding))
    arguments = {
        "env": {"MODE": OpaqueSecretRef(name="credential").model_dump(mode="json")}
    }
    reads = []

    def refuse_read(*args):
        reads.append(args)
        raise AssertionError("Diagnostic redaction must not read a secret value")

    monkeypatch.setattr(backend, "resolve", refuse_read)
    assert executor.secret_replacements(arguments) == ()
    await context.held.store.step(lambda tx: tx.delete(binding))
    assert executor.secret_replacements(arguments) == ()
    _commit(
        backend,
        SecretBindingOwnerKind.CONTEXT,
        executor.call.context_id,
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


@pytest.mark.anyio
@pytest.mark.parametrize(
    "owner_kind, owner_id",
    [
        (SecretBindingOwnerKind.CONTEXT, "foreign"),
        (SecretBindingOwnerKind.INSTANCE, str(LOCAL_INSTANCE_ID)),
    ],
)
async def test_opaque_redaction_never_falls_back_to_a_foreign_scope(
    context, owner_kind, owner_id
):
    executor = await _executor(context)
    _commit(
        executor.secrets.backend, owner_kind, owner_id, "foreign", "foreign-plaintext"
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
