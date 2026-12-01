from __future__ import annotations

import hashlib
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationKind,
    SecretOperationState,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretCommandIdReuseDetected,
    SecretOperationBackend,
    SecretOperationBackendCorrupt,
)
from perdura.primitive.identities import CommandId, SecretRevision


def _binding(name: str = "API_KEY") -> SecretBindingKey:
    return SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.INSTANCE,
        owner_id="instance-main",
        name=name,
    )


def _backend(tmp_path: Path) -> SecretOperationBackend:
    return SecretOperationBackend(
        tmp_path / "operations.json",
        LocalSecretBackend(tmp_path / "secrets.json"),
    )


def test_set_is_idempotent_by_command_id_and_resolves_exact_revision(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    binding = _binding()
    command_id = CommandId("settings:set-api-key")

    first = backend.set(command_id, binding, "sk-secret")
    repeated = backend.set(command_id, binding, "sk-secret")

    assert repeated == first
    assert first.kind is SecretOperationKind.SET
    assert first.state is SecretOperationState.PREPARED
    assert first.revision is not None
    assert backend.resolve(binding, first.revision) is None
    assert backend.resolve(binding, SecretRevision("another-revision")) is None
    backend.mark_committed(command_id)
    assert backend.resolve(binding, first.revision) == "sk-secret"


def test_issued_receipt_survives_rotation_rebind_and_backend_reopen(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    binding = _binding()
    original_command = CommandId("original-binding")
    backend.set(original_command, binding, "original-value")
    backend.mark_committed(original_command)
    original = backend.receipt(original_command)
    assert original is not None and original.revision is not None
    assert backend.verify_issued_receipt(original)

    for command, value in (
        (CommandId("rotate-binding"), "rotated-value"),
        (CommandId("rebound-binding"), "rebound-value"),
    ):
        if command == CommandId("rebound-binding"):
            remove = CommandId("remove-binding")
            backend.remove(remove, binding)
            backend.mark_committed(remove)
        backend.set(command, binding, value)
        backend.mark_committed(command)
        current = backend.receipt(command)
        assert current is not None and current.revision != original.revision
        backend = _backend(tmp_path)
        assert backend.verify_issued_receipt(original)
        assert backend.verify_issued_receipt(current)
        assert backend.resolve(binding, original.revision) is None
        assert backend.resolve(binding, current.revision) == value


def test_issued_receipt_verification_uses_durable_evidence_not_receipt_override(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    command = CommandId("issued-write")
    backend.set(command, _binding(), "value")
    backend.mark_committed(command)
    issued = backend.receipt(command)
    assert issued is not None
    forged = issued.model_copy(update={"revision": SecretRevision("forged")})

    class SubstitutedReceiptBackend(SecretOperationBackend):
        def receipt(self, command_id):
            return forged

    substituted = SubstitutedReceiptBackend(
        tmp_path / "operations.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    assert substituted.receipt(command) == forged
    assert substituted.verify_issued_receipt(issued)
    assert not substituted.verify_issued_receipt(forged)
    assert not substituted.verify_issued_receipt(
        issued.model_copy(update={"command_id": CommandId("never-issued")})
    )


def test_same_command_id_with_different_plaintext_is_rejected_without_leaking_values(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    command_id = CommandId("settings:set-api-key")
    backend.set(command_id, _binding(), "first-plaintext")

    with pytest.raises(SecretCommandIdReuseDetected) as captured:
        backend.set(command_id, _binding(), "different-plaintext")

    rendered = str(captured.value)
    _value_to_redact_1 = "first-plaintext"
    assert _value_to_redact_1 not in rendered
    _value_to_redact_2 = "different-plaintext"
    assert _value_to_redact_2 not in rendered


def test_same_command_id_cannot_change_operation_or_binding(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    command_id = CommandId("settings:one-intent")
    backend.set(command_id, _binding(), "secret")

    with pytest.raises(SecretCommandIdReuseDetected):
        backend.remove(command_id, _binding())
    with pytest.raises(SecretCommandIdReuseDetected):
        backend.set(command_id, _binding("OTHER_KEY"), "secret")


def test_revision_is_opaque_random_material_not_a_plaintext_hash(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    binding = _binding()
    plaintext = "stable-plaintext"

    first = backend.set(CommandId("settings:set-1"), binding, plaintext)
    second = backend.set(CommandId("settings:set-2"), binding, plaintext)

    assert first.revision is not None
    assert second.revision is not None
    assert first.revision != second.revision
    assert str(first.revision) != hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
    assert plaintext not in repr(first)


def test_pending_receipt_is_redacted_and_mark_committed_is_persistent(
    tmp_path: Path,
) -> None:
    path = tmp_path / "operations.json"
    secrets_path = tmp_path / "secrets.json"
    backend = SecretOperationBackend(path, LocalSecretBackend(secrets_path))
    command_id = CommandId("settings:set-api-key")
    receipt = backend.set(command_id, _binding(), "never-render-me")

    assert backend.pending_receipts() == (receipt,)

    committed = backend.mark_committed(command_id)
    restored = SecretOperationBackend(path, LocalSecretBackend(secrets_path))

    assert committed.state is SecretOperationState.FINALIZED
    assert restored.pending_receipts() == ()
    assert restored.receipt(command_id) == committed


def test_remove_is_idempotent_and_keeps_old_revision_until_commit(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    binding = _binding()
    set_receipt = backend.set(CommandId("settings:set"), binding, "secret")
    assert set_receipt.revision is not None
    backend.mark_committed(CommandId("settings:set"))

    remove_id = CommandId("settings:remove")
    first = backend.remove(remove_id, binding)
    repeated = backend.remove(remove_id, binding)

    assert first == repeated
    assert first.kind is SecretOperationKind.REMOVE
    assert first.state is SecretOperationState.PREPARED
    assert first.revision is None
    assert backend.resolve(binding, set_receipt.revision) == "secret"

    backend.mark_committed(remove_id)

    assert backend.resolve(binding, set_receipt.revision) is None


def test_recover_aborts_uncommitted_set_and_restores_previous_revision(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    binding = _binding()
    first = backend.set(CommandId("settings:set-1"), binding, "first")
    backend.mark_committed(CommandId("settings:set-1"))
    second = backend.set(CommandId("settings:set-2"), binding, "second")

    recovered = backend.recover(
        committed=frozenset(),
        uncommitted=frozenset({CommandId("settings:set-2")}),
    )

    assert recovered == ()
    assert backend.pending_receipts() == ()
    assert second.revision is not None
    assert first.revision is not None
    assert backend.resolve(binding, first.revision) == "first"
    assert backend.resolve(binding, second.revision) is None


def test_recover_commits_receipt_from_durable_command_evidence(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    command_id = CommandId("settings:set")
    receipt = backend.set(command_id, _binding(), "secret")

    recovered = backend.recover(
        committed=frozenset({command_id}),
        uncommitted=frozenset(),
    )

    assert recovered == (
        receipt.model_copy(update={"state": SecretOperationState.FINALIZED}),
    )
    assert backend.pending_receipts() == ()
    assert backend.receipt(command_id) == recovered[0]


def test_recover_leaves_an_operation_it_was_not_given_evidence_for_pending(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    decided_id = CommandId("instance:set")
    undecided_id = CommandId("context:set")
    backend.set(decided_id, _binding(), "instance-secret")
    undecided = backend.set(
        undecided_id,
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id="context-1",
            name="API_KEY",
        ),
        "context-secret",
    )

    backend.recover(committed=frozenset(), uncommitted=frozenset({decided_id}))

    assert backend.pending_receipts() == (undecided,)
    backend.recover(committed=frozenset({undecided_id}), uncommitted=frozenset())
    assert undecided.revision is not None
    assert backend.resolve(undecided.binding, undecided.revision) == "context-secret"


def test_recover_decides_every_operation_named_in_one_call(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    committed_ids = (CommandId("settings:set-a"), CommandId("settings:set-b"))
    uncommitted_id = CommandId("settings:set-c")
    committed = tuple(
        backend.set(command_id, _binding(name), name)
        for command_id, name in zip(committed_ids, ("FIRST", "SECOND"), strict=True)
    )
    aborted = backend.set(uncommitted_id, _binding("THIRD"), "THIRD")

    recovered = backend.recover(
        committed=frozenset(committed_ids),
        uncommitted=frozenset({uncommitted_id}),
    )

    assert tuple(receipt.command_id for receipt in recovered) == committed_ids
    assert backend.pending_receipts() == ()
    for receipt in committed:
        assert receipt.revision is not None
        assert (
            backend.resolve(receipt.binding, receipt.revision) == receipt.binding.name
        )
    assert aborted.revision is not None
    assert backend.resolve(aborted.binding, aborted.revision) is None


def test_recover_refuses_contradictory_evidence_for_one_command(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    command_id = CommandId("settings:set")
    prepared = backend.set(command_id, _binding(), "secret")

    with pytest.raises(ValueError):
        backend.recover(
            committed=frozenset({command_id}),
            uncommitted=frozenset({command_id}),
        )

    assert backend.pending_receipts() == (prepared,)


def test_owner_scoped_bindings_do_not_collide(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    instance_binding = _binding()
    context_binding = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT,
        owner_id="context-1",
        name="API_KEY",
    )

    instance_receipt = backend.set(
        CommandId("instance:set"), instance_binding, "instance-secret"
    )
    context_receipt = backend.set(
        CommandId("context:set"), context_binding, "context-secret"
    )

    assert instance_receipt.revision is not None
    assert context_receipt.revision is not None
    assert backend.resolve(instance_binding, instance_receipt.revision) is None
    assert backend.resolve(context_binding, context_receipt.revision) is None
    backend.mark_committed(CommandId("instance:set"))
    backend.mark_committed(CommandId("context:set"))
    assert (
        backend.resolve(instance_binding, instance_receipt.revision)
        == "instance-secret"
    )
    assert (
        backend.resolve(context_binding, context_receipt.revision) == "context-secret"
    )


def test_set_batch_uses_one_operation_receipt_and_finalizes_all_revisions(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    first = _binding("USERNAME")
    second = _binding("PASSWORD")
    command_id = CommandId("interaction:collect-secret")

    receipts = backend.set_batch(
        command_id,
        ((first, "alice"), (second, "sup3r-s3cret")),
    )

    assert tuple(item.binding for item in receipts) == (first, second)
    assert len(backend.pending_receipts()) == 1
    assert all(item.state is SecretOperationState.PREPARED for item in receipts)
    backend.mark_committed(command_id)
    assert all(
        backend.resolve(item.binding, item.revision) is not None for item in receipts
    )


def test_backend_file_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "operations.json"
    backend = SecretOperationBackend(
        path,
        LocalSecretBackend(tmp_path / "secrets.json"),
    )

    backend.set(CommandId("settings:set"), _binding(), "secret")

    assert path.stat().st_mode & 0o777 == 0o600
    _value_to_redact_3 = '"secret"'
    assert _value_to_redact_3 not in path.read_text(encoding="utf-8")


def test_generated_secret_retries_keep_the_original_opaque_revision_and_value(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    command_id = CommandId("webhook:generated")
    binding = _binding("webhook.generated")
    first = backend.set_generated(command_id, binding)
    assert backend.set_generated(command_id, binding) == first
    backend.mark_committed(command_id)
    assert first.revision is not None
    value = backend.resolve(binding, first.revision)
    assert isinstance(value, str) and len(value) >= 32
    repeated = backend.set_generated(command_id, binding)
    assert repeated.revision == first.revision
    assert backend.resolve(binding, repeated.revision) == value


def test_concurrent_generated_secret_retries_prepare_one_revision(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    command_id = CommandId("webhook:concurrent")
    binding = _binding("webhook.concurrent")
    with ThreadPoolExecutor(max_workers=4) as workers:
        receipts = tuple(
            workers.map(lambda _: backend.set_generated(command_id, binding), range(8))
        )
    assert len({receipt.revision for receipt in receipts}) == 1
    assert len(backend.pending_receipts()) == 1


@pytest.mark.parametrize(
    "prior", ["other_binding", "remove", "batch", "aborted", "missing_plaintext"]
)
def test_generated_secret_retry_refuses_contradictory_or_missing_authority(
    tmp_path: Path, prior: str
) -> None:
    plaintext = LocalSecretBackend(tmp_path / "secrets.json")
    backend = SecretOperationBackend(tmp_path / "operations.json", plaintext)
    command_id = CommandId("webhook:retry-refusal")
    binding = _binding("webhook.retry")
    if prior == "other_binding":
        backend.set(command_id, _binding("other"), "existing-value")
    elif prior == "remove":
        backend.remove(command_id, binding)
    elif prior == "batch":
        backend.set_batch(
            command_id, ((binding, "value-one"), (_binding("second"), "value-two"))
        )
    else:
        backend.set_generated(command_id, binding)
        if prior == "aborted":
            backend.recover(committed=frozenset(), uncommitted=frozenset({command_id}))
        else:
            for name in plaintext.list_names():
                plaintext.delete(name)
    before = backend.receipt(command_id)
    with pytest.raises(RuntimeError):
        backend.set_generated(command_id, binding)
    assert backend.receipt(command_id) == before


def test_current_secret_fixture_reads_its_committed_receipt(tmp_path: Path) -> None:
    fixture = (
        Path(__file__).parents[4]
        / "fixtures/persisted/secret_operation_1/document.json"
    )
    receipt_path = tmp_path / "operations.json"
    shutil.copyfile(fixture, receipt_path)
    backend = SecretOperationBackend(
        receipt_path, LocalSecretBackend(tmp_path / "secrets.json")
    )
    receipt = backend.receipt(CommandId("remove-current"))
    assert receipt is not None
    assert receipt.state is SecretOperationState.FINALIZED
    assert receipt.kind is SecretOperationKind.REMOVE


@pytest.mark.parametrize("offset", (-1, 1))
def test_other_document_revisions_are_refused_without_rewriting(
    tmp_path: Path, offset: int
) -> None:
    backend = _backend(tmp_path)
    backend.remove(CommandId("remove-current"), _binding())
    receipt_path = tmp_path / "operations.json"
    document = json.loads(receipt_path.read_bytes())
    document["format_revision"] += offset
    receipt_path.write_text(json.dumps(document))
    before = receipt_path.read_bytes()
    with pytest.raises(SecretOperationBackendCorrupt):
        backend.pending_receipts()
    assert receipt_path.read_bytes() == before
