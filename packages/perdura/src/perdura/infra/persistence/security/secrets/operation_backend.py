"""Secret values stored under the immutable revision their write derives."""

from __future__ import annotations

import hmac
import secrets
from hashlib import sha256
from threading import RLock

from perdura.app.secret_operations import SecretBindingKey
from perdura.infra.persistence.security.secrets.backend import ISecretBackend
from perdura.primitive.identities import CommandId, SecretRevision
from perdura.primitive.json import dump_json

_VALUE_PREFIX = "perdura-operation:"
_REVISION_KEY_NAME = "perdura-operation-revision-key"


class SecretOperationBackend:
    """Write each value once, before the command that names its revision commits.

    Committed Instance and Context state alone says which revision is in force.
    A revision is keyed by a secret of this store, so it discloses nothing about
    the value it names. Repeating a write repeats its revision, and another
    value under the same command gets another revision, which the owner's
    command receipt refuses.
    """

    def __init__(self, backend: ISecretBackend) -> None:
        self._backend = backend
        self._lock = RLock()
        # Values this process wrote may still await their commit.
        self._written: set[str] = set()

    def set(
        self, command_id: CommandId, binding: SecretBindingKey, plaintext: str
    ) -> SecretRevision:
        with self._lock:
            revision = self._revision("set", command_id, binding, plaintext)
            self._write(_backend_name(binding, revision), plaintext)
            return revision

    def set_generated(
        self, command_id: CommandId, binding: SecretBindingKey
    ) -> SecretRevision:
        """Generate a value once; a retry returns the revision already stored."""
        with self._lock:
            revision = self._revision("generated", command_id, binding, "")
            name = _backend_name(binding, revision)
            self._write(name, self._backend.get(name) or secrets.token_urlsafe(32))
            return revision

    def resolve(
        self, binding: SecretBindingKey, revision: SecretRevision
    ) -> str | None:
        return self._backend.get(_backend_name(binding, revision))

    def delete(self, binding: SecretBindingKey, revision: SecretRevision) -> None:
        """Delete a value whose revision committed state has superseded."""
        with self._lock:
            self._backend.delete(_backend_name(binding, revision))

    def delete_unreferenced(
        self, referenced: frozenset[tuple[SecretBindingKey, SecretRevision]]
    ) -> None:
        """Delete values an earlier process left that no committed state names."""
        kept = {_backend_name(binding, revision) for binding, revision in referenced}
        with self._lock:
            for name in self._backend.list_names():
                if (
                    name.startswith(_VALUE_PREFIX)
                    and name not in kept
                    and name not in self._written
                ):
                    self._backend.delete(name)

    def _write(self, name: str, plaintext: str) -> None:
        self._written.add(name)
        self._backend.set(name, plaintext)

    def _revision(
        self, kind: str, command_id: CommandId, binding: SecretBindingKey, value: str
    ) -> SecretRevision:
        key = self._backend.get(_REVISION_KEY_NAME)
        if key is None:
            key = secrets.token_urlsafe(32)
            self._backend.set(_REVISION_KEY_NAME, key)
        identity = dump_json(
            [kind, str(command_id), binding.model_dump(mode="json"), value]
        )
        return SecretRevision(
            hmac.new(key.encode(), identity.encode(), sha256).hexdigest()
        )


def _backend_name(binding: SecretBindingKey, revision: SecretRevision) -> str:
    identity = "\x00".join((binding.owner_kind.value, binding.owner_id, binding.name))
    digest = sha256(identity.encode("utf-8")).hexdigest()
    return f"{_VALUE_PREFIX}{binding.owner_kind.value}:{digest}:{revision}"


__all__ = ["SecretOperationBackend"]
