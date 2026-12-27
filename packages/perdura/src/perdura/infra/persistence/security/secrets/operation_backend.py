"""Secret values stored under the immutable revision their write derives."""

from __future__ import annotations

import hmac
import secrets
from collections import Counter, deque
from collections.abc import Callable
from functools import partial
from hashlib import sha256
from threading import Lock, RLock

from perdura.app.secret_operations import SecretBindingKey
from perdura.app.secret_reads import from_store
from perdura.infra.persistence.security.secrets.backend import ISecretBackend
from perdura.primitive.identities import CommandId, SecretRevision
from perdura.primitive.json import dump_json

_VALUE_PREFIX = "perdura-operation:"
REVISION_KEY_NAME = "perdura-operation-revision-key"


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
        # Held while the store answers, which may take as long as a person does.
        self._lock = RLock()
        # Guards what follows, and is never held while the store answers.
        self._uses_lock = Lock()
        # How often this process wrote each value, and how many writes use it.
        self._written: Counter[str] = Counter()
        self._in_use: Counter[str] = Counter()
        self._left: deque[tuple[SecretBindingKey, SecretRevision]] = deque()
        self._tell: Callable[[], None] | None = None

    def set(
        self, command_id: CommandId, binding: SecretBindingKey, plaintext: str
    ) -> SecretRevision:
        with self._lock:
            revision = self._revision("set", command_id, binding, plaintext)
            self._write(binding, revision, plaintext)
            return revision

    def set_generated(
        self, command_id: CommandId, binding: SecretBindingKey
    ) -> SecretRevision:
        """Generate a value once; a retry returns the revision already stored."""
        with self._lock:
            revision = self._revision("generated", command_id, binding, "")
            stored = self._backend.get(_backend_name(binding, revision))
            self._write(binding, revision, stored or secrets.token_urlsafe(32))
            return revision

    def resolve(
        self, binding: SecretBindingKey, revision: SecretRevision
    ) -> str | None:
        name = _backend_name(binding, revision)
        stored = from_store(name, partial(self._stored, name))
        return stored[0] if stored else None

    def _stored(self, name: str) -> tuple[str, ...]:
        value = self._backend.get(name)
        return () if value is None else (value,)

    def delete(self, binding: SecretBindingKey, revision: SecretRevision) -> None:
        """Delete a value whose revision committed state has superseded."""
        with self._lock:
            self._backend.delete(_backend_name(binding, revision))

    def release(self, binding: SecretBindingKey, revision: SecretRevision) -> None:
        with self._uses_lock:
            self._in_use[_backend_name(binding, revision)] -= 1

    def leave(self, binding: SecretBindingKey, revision: SecretRevision) -> None:
        with self._uses_lock:
            self._left.append((binding, revision))
            if self._tell is not None:
                self._tell()

    def tell_of_left(self, tell: Callable[[], None] | None) -> None:
        """Call ``tell`` from any thread whenever a value is left; None ends that."""

        with self._uses_lock:
            self._tell = tell

    def next_left(self) -> tuple[SecretBindingKey, SecretRevision] | None:
        with self._uses_lock:
            return self._left.popleft() if self._left else None

    def unused(self, binding: SecretBindingKey, revision: SecretRevision) -> int | None:
        """A mark for ``delete_unused``, or None while a write uses the value."""

        name = _backend_name(binding, revision)
        with self._uses_lock:
            return None if self._in_use[name] else self._written[name]

    def delete_unused(
        self, binding: SecretBindingKey, revision: SecretRevision, mark: int
    ) -> None:
        """Delete the value unless a write used it since ``mark`` was taken."""

        with self._lock:
            if self.unused(binding, revision) == mark:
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
                    and not self._was_written(name)
                ):
                    self._backend.delete(name)

    def _was_written(self, name: str) -> bool:
        with self._uses_lock:
            return self._written[name] > 0

    def _write(
        self, binding: SecretBindingKey, revision: SecretRevision, plaintext: str
    ) -> None:
        name = _backend_name(binding, revision)
        with self._uses_lock:
            self._written[name] += 1
            self._in_use[name] += 1
        try:
            self._backend.set(name, plaintext)
        except BaseException:
            # The store may have kept the value although it reports a failure.
            self.release(binding, revision)
            self.leave(binding, revision)
            raise

    def _revision(
        self, kind: str, command_id: CommandId, binding: SecretBindingKey, value: str
    ) -> SecretRevision:
        key = self._backend.get(REVISION_KEY_NAME)
        if key is None:
            key = secrets.token_urlsafe(32)
            self._backend.set(REVISION_KEY_NAME, key)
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


__all__ = ["REVISION_KEY_NAME", "SecretOperationBackend"]
