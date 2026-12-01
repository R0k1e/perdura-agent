"""Secret bytes are finalized only by the owning canonical commit receipt."""

from pathlib import Path

import pytest
from helpers.instance_state import build_empty_instance_state
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationState,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.secret_operation_recovery import SecretOperationRecovery
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
)


class Instance:
    state = build_empty_instance_state()

    def __init__(self, receipt: CommandCommitReceipt | None):
        self.receipt = receipt
        self.unavailable = False

    async def read_instance_command_receipt(self, command_id):
        if self.unavailable:
            raise RuntimeError("Instance evidence unavailable")
        return self.receipt


class Contexts:
    async def read_command_receipt(self, context_id, command_id):
        raise AssertionError("Unknown Context evidence must not be fabricated")


@pytest.mark.anyio
async def test_live_preparations_are_not_aborted_by_startup_reconciliation(
    tmp_path: Path,
):
    backend = SecretOperationBackend(
        tmp_path / "operations.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    recovery = SecretOperationRecovery(
        backend, instance=Instance(None), contexts=Contexts()
    )
    await recovery.recover_instance()
    live_instance = backend.set(
        CommandId("live-instance-secret"),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE,
            owner_id="local",
            name="credential",
        ),
        "live-instance-bytes",
    )
    live_context = backend.set(
        CommandId("live-context-secret"),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id="provisioning-context",
            name="credential",
        ),
        "live-context-bytes",
    )
    await recovery.recover_instance()
    assert backend.pending_receipts() == (live_instance, live_context)


@pytest.mark.anyio
@pytest.mark.parametrize("committed", (False, True))
async def test_instance_receipt_does_not_decide_another_contexts_pending_secret(
    tmp_path: Path, committed: bool
):
    backend = SecretOperationBackend(
        tmp_path / "operations.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    command_id = CommandId("instance-secret")
    binding = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.INSTANCE, owner_id="local", name="credential"
    )
    prepared = backend.set(command_id, binding, "instance-bytes")
    foreign = backend.set(
        CommandId("context-secret"),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id="absent-context",
            name="credential",
        ),
        "context-bytes",
    )
    receipt = (
        CommandCommitReceipt(
            command_fingerprint=CommandFingerprint("f" * 64),
            receipt=AppendReceipt(
                first_position=LogPosition(1),
                last_position=LogPosition(1),
                message_ids=(MessageId("fact"),),
            ),
        )
        if committed
        else None
    )
    recovery = SecretOperationRecovery(
        backend, instance=Instance(receipt), contexts=Contexts()
    )
    await recovery.recover_instance()
    current = backend.receipt(command_id)
    assert current is not None
    assert current.state is (
        SecretOperationState.FINALIZED if committed else SecretOperationState.ABORTED
    )
    remaining = backend.receipt(foreign.command_id)
    assert remaining is not None and remaining.state is SecretOperationState.PREPARED
    if committed:
        assert backend.resolve(binding, prepared.revision) == "instance-bytes"


@pytest.mark.anyio
async def test_unreadable_commit_evidence_leaves_prepared_revision_pending(
    tmp_path: Path,
):
    backend = SecretOperationBackend(
        tmp_path / "operations.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    command = CommandId("secret")
    backend.set(
        command,
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE,
            owner_id="local",
            name="credential",
        ),
        "bytes",
    )
    instance = Instance(None)
    instance.unavailable = True
    with pytest.raises(RuntimeError, match="evidence unavailable"):
        await SecretOperationRecovery(
            backend, instance=instance, contexts=Contexts()
        ).recover_instance()
    receipt = backend.receipt(command)
    assert receipt is not None and receipt.state is SecretOperationState.PREPARED
