"""Idempotent owner-scoped operations for the configured local secret backend."""

from __future__ import annotations

import secrets
from hashlib import sha256
from pathlib import Path
from threading import RLock

from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretOperationKind,
    SecretOperationReceipt,
    SecretOperationState,
)
from perdura.infra.persistence.security.secrets.backend import ISecretBackend
from perdura.infra.persistence.security.secrets.secret_io import write_owner_only_text
from perdura.primitive.identities import CommandId, SecretRevision
from perdura.primitive.json import dump_json, load_json
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from transitions import Machine

OPERATION_DOCUMENT_FORMAT_ID = "perdura.secret-operation"
OPERATION_DOCUMENT_FORMAT_REVISION = 1


class SecretCommandIdReuseDetected(RuntimeError):
    """A CommandId was reused for another secret operation or plaintext."""

    def __init__(
        self,
        *,
        command_id: CommandId,
        stored_kind: SecretOperationKind,
        requested_kind: SecretOperationKind,
        stored_binding: SecretBindingKey,
        requested_binding: SecretBindingKey,
    ) -> None:
        super().__init__(
            "SecretOperationBackend: CommandId reuse does not match the "
            "original secret operation; "
            f"command_id={command_id!r} stored_kind={stored_kind.value!r} "
            f"requested_kind={requested_kind.value!r} "
            f"stored_binding={stored_binding!r} "
            f"requested_binding={requested_binding!r}"
        )


class SecretOperationBackendCorrupt(RuntimeError):
    """The configured local secret backend cannot be decoded safely."""


class _StoredBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key: SecretBindingKey
    revision: SecretRevision


class _StoredOperationEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    binding: SecretBindingKey
    plaintext_digest: str | None = Field(default=None, repr=False)
    revision: SecretRevision | None
    previous_revision: SecretRevision | None = None


class _StoredOperation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    command_id: CommandId
    kind: SecretOperationKind
    binding: SecretBindingKey
    plaintext_digest: str | None = Field(default=None, repr=False)
    revision: SecretRevision | None
    previous_revision: SecretRevision | None = None
    state: SecretOperationState = SecretOperationState.PREPARED
    entries: tuple[_StoredOperationEntry, ...] = ()

    def receipt(self) -> SecretOperationReceipt:
        return SecretOperationReceipt(
            command_id=self.command_id,
            kind=self.kind,
            binding=self.binding,
            revision=self.revision,
            state=self.state,
        )


class _StoredDocument(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    format_id: str = OPERATION_DOCUMENT_FORMAT_ID
    format_revision: int = OPERATION_DOCUMENT_FORMAT_REVISION
    bindings: tuple[_StoredBinding, ...] = ()
    operations: tuple[_StoredOperation, ...] = ()


class _CommittedOperation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    bindings: tuple[_StoredBinding, ...]
    operations: tuple[_StoredOperation, ...]
    receipt: SecretOperationReceipt


class SecretOperationBackend:
    """Idempotent secret writes over the configured plaintext backend.

    The receipt file stores only owner identities, digests, opaque revisions,
    and commit state. Plaintext exists only in the configured secret backend.
    """

    def __init__(self, receipt_path: Path, backend: ISecretBackend) -> None:
        self._path = receipt_path
        self._backend = backend
        self._lock = RLock()

    def set_generated(
        self, command_id: CommandId, binding: SecretBindingKey
    ) -> SecretOperationReceipt:
        """Generate once under the same receipt and lock as an ordinary SET."""
        with self._lock:
            existing = self._operation(self._load(), command_id)
            if existing is None:
                return self.set(command_id, binding, secrets.token_urlsafe(32))
            entries = _operation_entries(existing)
            if (
                existing.kind is not SecretOperationKind.SET
                or existing.binding != binding
                or len(entries) != 1
                or entries[0].binding != binding
            ):
                raise SecretCommandIdReuseDetected(
                    command_id=command_id,
                    stored_kind=existing.kind,
                    requested_kind=SecretOperationKind.SET,
                    stored_binding=existing.binding,
                    requested_binding=binding,
                )
            if existing.state is SecretOperationState.ABORTED:
                raise RuntimeError("Generated secret operation was aborted")
            revision = entries[0].revision
            if revision is None:
                raise RuntimeError("Generated secret operation has no opaque revision")
            retained = self._backend.get(_backend_name(binding, revision))
            if (
                retained is None
                or _plaintext_digest(retained) != entries[0].plaintext_digest
            ):
                raise RuntimeError(
                    "Generated secret operation's retained value is unavailable"
                )
            return existing.receipt()

    def set(
        self,
        command_id: CommandId,
        binding: SecretBindingKey,
        plaintext: str,
    ) -> SecretOperationReceipt:
        with self._lock:
            document = self._load()
            existing = self._operation(document, command_id)
            plaintext_digest = _plaintext_digest(plaintext)
            if existing is not None:
                self._require_matching_operation(
                    existing,
                    kind=SecretOperationKind.SET,
                    binding=binding,
                    plaintext_digest=plaintext_digest,
                )
                if existing.revision is None:
                    raise RuntimeError(
                        "SecretOperationBackend.set: existing SET operation has no revision; "
                        f"command_id={command_id!r}"
                    )
                self._backend.set(_backend_name(binding, existing.revision), plaintext)
                return existing.receipt()

            revision = SecretRevision(secrets.token_urlsafe(24))
            operation = _StoredOperation(
                command_id=command_id,
                kind=SecretOperationKind.SET,
                binding=binding,
                plaintext_digest=plaintext_digest,
                revision=revision,
                previous_revision=(
                    next(
                        (
                            item.revision
                            for item in document.bindings
                            if item.key == binding
                        ),
                        None,
                    )
                ),
            )
            prepared_document = _StoredDocument(
                bindings=document.bindings,
                operations=self._append_operation(document.operations, operation),
            )
            self._save(prepared_document)
            self._backend.set(_backend_name(binding, revision), plaintext)
            self._save(prepared_document)
            return operation.receipt()

    def remove(
        self,
        command_id: CommandId,
        binding: SecretBindingKey,
    ) -> SecretOperationReceipt:
        with self._lock:
            document = self._load()
            existing = self._operation(document, command_id)
            if existing is not None:
                self._require_matching_operation(
                    existing,
                    kind=SecretOperationKind.REMOVE,
                    binding=binding,
                    plaintext_digest=None,
                )
                return existing.receipt()

            operation = _StoredOperation(
                command_id=command_id,
                kind=SecretOperationKind.REMOVE,
                binding=binding,
                revision=None,
                previous_revision=next(
                    (
                        item.revision
                        for item in document.bindings
                        if item.key == binding
                    ),
                    None,
                ),
            )
            next_document = _StoredDocument(
                bindings=document.bindings,
                operations=self._append_operation(document.operations, operation),
            )
            self._save(next_document)
            return operation.receipt()

    def set_batch(
        self,
        command_id: CommandId,
        fields: tuple[tuple[SecretBindingKey, str], ...],
    ) -> tuple[SecretOperationReceipt, ...]:
        """Prepare one durable operation record for an all-or-nothing field set."""

        if not fields:
            raise ValueError(
                "SecretOperationBackend.set_batch: at least one field is required; "
                f"command_id={command_id!r}"
            )
        binding_keys = tuple(binding for binding, _plaintext in fields)
        if len(binding_keys) != len(set(binding_keys)):
            raise ValueError(
                "SecretOperationBackend.set_batch: binding keys must be unique; "
                f"command_id={command_id!r} bindings={binding_keys!r}"
            )
        with self._lock:
            document = self._load()
            existing = self._operation(document, command_id)
            digests = tuple(
                (binding, _plaintext_digest(plaintext)) for binding, plaintext in fields
            )
            if existing is not None:
                self._require_matching_batch(existing, digests)
                for entry, (_binding, plaintext) in zip(
                    _operation_entries(existing), fields, strict=True
                ):
                    if entry.revision is None:
                        raise RuntimeError(
                            "SecretOperationBackend.set_batch: existing entry has no revision; "
                            f"command_id={command_id!r}"
                        )
                    self._backend.set(
                        _backend_name(entry.binding, entry.revision),
                        plaintext,
                    )
                return _batch_receipts(existing)

            entries = tuple(
                _StoredOperationEntry(
                    binding=binding,
                    plaintext_digest=digest,
                    revision=SecretRevision(secrets.token_urlsafe(24)),
                    previous_revision=next(
                        (
                            item.revision
                            for item in document.bindings
                            if item.key == binding
                        ),
                        None,
                    ),
                )
                for binding, digest in digests
            )
            operation = _StoredOperation(
                command_id=command_id,
                kind=SecretOperationKind.SET,
                binding=entries[0].binding,
                plaintext_digest=entries[0].plaintext_digest,
                revision=entries[0].revision,
                previous_revision=entries[0].previous_revision,
                entries=entries,
            )
            prepared_document = _StoredDocument(
                bindings=document.bindings,
                operations=self._append_operation(document.operations, operation),
            )
            self._save(prepared_document)
            for entry, (_binding, plaintext) in zip(entries, fields, strict=True):
                if entry.revision is None:
                    raise RuntimeError(
                        "SecretOperationBackend.set_batch: prepared entry has no revision; "
                        f"command_id={command_id!r}"
                    )
                self._backend.set(
                    _backend_name(entry.binding, entry.revision),
                    plaintext,
                )
            return _batch_receipts(operation)

    def resolve(
        self,
        binding: SecretBindingKey,
        revision: SecretRevision,
    ) -> str | None:
        with self._lock:
            document = self._load()
            stored = next(
                (item for item in document.bindings if item.key == binding),
                None,
            )
            if stored is None or stored.revision != revision:
                return None
            value = self._backend.get(_backend_name(binding, revision))
            return value

    def pending_receipts(self) -> tuple[SecretOperationReceipt, ...]:
        with self._lock:
            document = self._load()
            return tuple(
                operation.receipt()
                for operation in document.operations
                if operation.state
                in {
                    SecretOperationState.PREPARED,
                    SecretOperationState.DOMAIN_COMMITTED,
                }
            )

    def receipt(self, command_id: CommandId) -> SecretOperationReceipt | None:
        with self._lock:
            operation = self._operation(self._load(), command_id)
            return None if operation is None else operation.receipt()

    def verify_issued_receipt(self, receipt: SecretOperationReceipt) -> bool:
        """Match original durable write evidence independently of value rotation."""
        with self._lock:
            operation = self._operation(self._load(), receipt.command_id)
            return operation is not None and operation.receipt() == receipt

    def recover(
        self,
        *,
        committed: frozenset[CommandId],
        uncommitted: frozenset[CommandId],
    ) -> tuple[SecretOperationReceipt, ...]:
        """Reconcile the named pending work with durable Actor commit evidence.

        A command in ``committed`` has a commit receipt and is finalized. A
        command in ``uncommitted`` has none and is aborted: prepared revisions
        are deleted and the previously committed binding remains
        authoritative. A pending operation named in neither set stays pending,
        because its owner's evidence has not been read.
        """

        contradictory = committed & uncommitted
        if contradictory:
            raise ValueError(
                "SecretOperationBackend.recover: a command cannot be both "
                "committed and uncommitted; "
                f"command_ids={tuple(sorted(contradictory))!r}"
            )
        decided = committed | uncommitted
        with self._lock:
            document = self._load()
            pending = tuple(
                operation
                for operation in document.operations
                if operation.command_id in decided
                and operation.state
                in {
                    SecretOperationState.PREPARED,
                    SecretOperationState.DOMAIN_COMMITTED,
                }
            )
            if not pending:
                return ()

            committed_receipts: list[SecretOperationReceipt] = []
            retained_operations = list(document.operations)
            bindings = document.bindings
            for operation in pending:
                if operation.command_id in committed:
                    finalized = self._commit_operation(
                        document=_StoredDocument(
                            bindings=bindings,
                            operations=tuple(retained_operations),
                        ),
                        operation=operation,
                    )
                    bindings = finalized.bindings
                    retained_operations = list(finalized.operations)
                    committed_receipts.append(finalized.receipt)
                    continue

                bindings = self._abort_operation(
                    bindings=bindings,
                    operation=operation,
                )
                retained_operations = [
                    candidate.model_copy(update={"state": SecretOperationState.ABORTED})
                    if candidate.command_id == operation.command_id
                    else candidate
                    for candidate in retained_operations
                ]

            self._save(
                _StoredDocument(
                    bindings=bindings,
                    operations=tuple(retained_operations),
                )
            )
            return tuple(committed_receipts)

    def mark_committed(self, command_id: CommandId) -> SecretOperationReceipt:
        with self._lock:
            document = self._load()
            existing = self._operation(document, command_id)
            if existing is None:
                raise KeyError(
                    "SecretOperationBackend.mark_committed: operation does "
                    f"not exist; command_id={command_id!r}"
                )
            committed = self._commit_operation(document=document, operation=existing)
            self._save(
                _StoredDocument(
                    bindings=committed.bindings,
                    operations=committed.operations,
                )
            )
            return committed.receipt

    def _commit_operation(
        self,
        *,
        document: _StoredDocument,
        operation: _StoredOperation,
    ) -> _CommittedOperation:
        if operation.state is SecretOperationState.FINALIZED:
            return _CommittedOperation(
                bindings=document.bindings,
                operations=document.operations,
                receipt=operation.receipt(),
            )
        if operation.state is SecretOperationState.ABORTED:
            raise RuntimeError(
                "SecretOperationBackend._commit_operation: aborted operation cannot be finalized; "
                f"command_id={operation.command_id!r}"
            )
        domain_committed = operation.model_copy(
            update={
                "state": _advance_operation_state(
                    operation.state,
                    SecretOperationState.DOMAIN_COMMITTED,
                )
            }
        )
        if operation.kind is SecretOperationKind.REMOVE:
            bindings = tuple(
                stored
                for stored in document.bindings
                if stored.key != operation.binding
            )
            if operation.previous_revision is not None:
                self._delete_revision(operation.binding, operation.previous_revision)
        else:
            bindings = document.bindings
            for entry in _operation_entries(operation):
                if entry.revision is None:
                    raise RuntimeError(
                        "SecretOperationBackend._commit_operation: SET entry has no revision; "
                        f"command_id={operation.command_id!r}"
                    )
                bindings = self._replace_binding(
                    bindings,
                    replacement=_StoredBinding(
                        key=entry.binding,
                        revision=entry.revision,
                    ),
                )
                if entry.previous_revision is not None:
                    self._delete_revision(entry.binding, entry.previous_revision)
        finalized = domain_committed.model_copy(
            update={
                "state": _advance_operation_state(
                    domain_committed.state,
                    SecretOperationState.FINALIZED,
                )
            }
        )
        operations = tuple(
            finalized if candidate.command_id == operation.command_id else candidate
            for candidate in document.operations
        )
        return _CommittedOperation(
            bindings=bindings,
            operations=operations,
            receipt=finalized.receipt(),
        )

    def _abort_operation(
        self,
        *,
        bindings: tuple[_StoredBinding, ...],
        operation: _StoredOperation,
    ) -> tuple[_StoredBinding, ...]:
        if operation.kind is SecretOperationKind.SET:
            for entry in _operation_entries(operation):
                if entry.revision is not None:
                    self._delete_revision(entry.binding, entry.revision)
        return bindings

    def _delete_revision(
        self,
        binding: SecretBindingKey,
        revision: SecretRevision,
    ) -> None:
        self._backend.delete(_backend_name(binding, revision))

    def _load(self) -> _StoredDocument:
        if not self._path.exists():
            return _StoredDocument()
        try:
            raw = load_json(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("secret operation document must be an object")
            if (
                raw.get("format_id") != OPERATION_DOCUMENT_FORMAT_ID
                or raw.get("format_revision") != OPERATION_DOCUMENT_FORMAT_REVISION
            ):
                raise ValueError("secret operation format is not current")
            document = _StoredDocument.model_validate(raw)
            if (
                document.format_id != OPERATION_DOCUMENT_FORMAT_ID
                or document.format_revision != OPERATION_DOCUMENT_FORMAT_REVISION
            ):
                raise ValueError("secret operation format is not current")
            return document
        except (OSError, TypeError, ValueError, ValidationError):
            raise SecretOperationBackendCorrupt(
                "SecretOperationBackend._load: operation receipt file "
                f"is unreadable; path={self._path!s}"
            ) from None

    def _save(self, document: _StoredDocument) -> None:
        payload = document.model_dump(mode="json")
        write_owner_only_text(self._path, dump_json(payload))

    @staticmethod
    def _operation(
        document: _StoredDocument,
        command_id: CommandId,
    ) -> _StoredOperation | None:
        return next(
            (
                operation
                for operation in document.operations
                if operation.command_id == command_id
            ),
            None,
        )

    @staticmethod
    def _replace_binding(
        bindings: tuple[_StoredBinding, ...],
        *,
        replacement: _StoredBinding,
    ) -> tuple[_StoredBinding, ...]:
        retained = tuple(
            binding for binding in bindings if binding.key != replacement.key
        )
        return tuple(sorted((*retained, replacement), key=_binding_sort_key))

    @staticmethod
    def _append_operation(
        operations: tuple[_StoredOperation, ...],
        operation: _StoredOperation,
    ) -> tuple[_StoredOperation, ...]:
        return (*operations, operation)

    @staticmethod
    def _require_matching_operation(
        existing: _StoredOperation,
        *,
        kind: SecretOperationKind,
        binding: SecretBindingKey,
        plaintext_digest: str | None,
    ) -> None:
        if (
            existing.kind is kind
            and existing.binding == binding
            and existing.plaintext_digest == plaintext_digest
        ):
            return
        raise SecretCommandIdReuseDetected(
            command_id=existing.command_id,
            stored_kind=existing.kind,
            requested_kind=kind,
            stored_binding=existing.binding,
            requested_binding=binding,
        )

    @staticmethod
    def _require_matching_batch(
        existing: _StoredOperation,
        requested: tuple[tuple[SecretBindingKey, str], ...],
    ) -> None:
        stored_entries = _operation_entries(existing)
        stored_identity = tuple(
            (entry.binding, entry.plaintext_digest) for entry in stored_entries
        )
        if existing.kind is SecretOperationKind.SET and stored_identity == requested:
            return
        first_binding = (
            stored_entries[0].binding if stored_entries else existing.binding
        )
        raise SecretCommandIdReuseDetected(
            command_id=existing.command_id,
            stored_kind=existing.kind,
            requested_kind=SecretOperationKind.SET,
            stored_binding=first_binding,
            requested_binding=requested[0][0],
        )


def _binding_sort_key(binding: _StoredBinding) -> tuple[str, str, str]:
    return (
        binding.key.owner_kind.value,
        binding.key.owner_id,
        binding.key.name,
    )


def _operation_entries(
    operation: _StoredOperation,
) -> tuple[_StoredOperationEntry, ...]:
    if operation.entries:
        return operation.entries
    return (
        _StoredOperationEntry(
            binding=operation.binding,
            plaintext_digest=operation.plaintext_digest,
            revision=operation.revision,
            previous_revision=operation.previous_revision,
        ),
    )


def _batch_receipts(
    operation: _StoredOperation,
) -> tuple[SecretOperationReceipt, ...]:
    return tuple(
        SecretOperationReceipt(
            command_id=operation.command_id,
            kind=operation.kind,
            binding=entry.binding,
            revision=entry.revision,
            state=operation.state,
        )
        for entry in _operation_entries(operation)
    )


def _plaintext_digest(plaintext: str) -> str:
    return sha256(plaintext.encode("utf-8")).hexdigest()


class _OperationTransitionModel:
    def __init__(self, state: str) -> None:
        self.state = state


def _advance_operation_state(
    current: SecretOperationState,
    target: SecretOperationState,
) -> SecretOperationState:
    if current is target:
        return current
    model = _OperationTransitionModel(current.value)
    machine = Machine(
        model=model,
        states=tuple(item.value for item in SecretOperationState),
        transitions=(
            {
                "trigger": "domain_commit",
                "source": SecretOperationState.PREPARED.value,
                "dest": SecretOperationState.DOMAIN_COMMITTED.value,
            },
            {
                "trigger": "finalize",
                "source": SecretOperationState.DOMAIN_COMMITTED.value,
                "dest": SecretOperationState.FINALIZED.value,
            },
            {
                "trigger": "abort",
                "source": (
                    SecretOperationState.PREPARED.value,
                    SecretOperationState.DOMAIN_COMMITTED.value,
                ),
                "dest": SecretOperationState.ABORTED.value,
            },
        ),
        initial=current.value,
        auto_transitions=False,
    )
    trigger_by_target = {
        SecretOperationState.DOMAIN_COMMITTED: "domain_commit",
        SecretOperationState.FINALIZED: "finalize",
        SecretOperationState.ABORTED: "abort",
    }
    trigger = trigger_by_target.get(target)
    if trigger is None:
        raise ValueError(
            "SecretOperationBackend._advance_operation_state: unsupported target; "
            f"current={current.value!r} target={target.value!r}"
        )
    machine.dispatch(trigger)
    return SecretOperationState(model.state)


def _backend_name(binding: SecretBindingKey, revision: SecretRevision) -> str:
    identity = "\x00".join((binding.owner_kind.value, binding.owner_id, binding.name))
    digest = sha256(identity.encode("utf-8")).hexdigest()
    return f"perdura-operation:{binding.owner_kind.value}:{digest}:{revision}"


__all__ = [
    "OPERATION_DOCUMENT_FORMAT_ID",
    "OPERATION_DOCUMENT_FORMAT_REVISION",
    "SecretCommandIdReuseDetected",
    "SecretOperationBackend",
    "SecretOperationBackendCorrupt",
]
