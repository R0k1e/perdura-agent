"""The one way a command binds values it puts into the secret store.

A store may answer only after a person did, so nobody may wait behind a write.
`write_secrets` runs an attempt under its hold. An attempt that names values the
store does not have yet gives the hold back, the values are stored, and the
attempt runs again from its first check. Only an attempt whose values are all
stored commits.

A value is in use until its write ends. What a write leaves behind without
having seen that committed state names it goes to the store's owner, which
deletes it once it has read that state.
"""

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from functools import partial
from threading import Lock

from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
from perdura.app.secret_reads import off_the_event_loop
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import (
    CommandId,
    SecretBindingId,
    SecretName,
    SecretRevision,
)
from pydantic import BaseModel, ConfigDict, Field


class PreparedSecretBinding(BaseModel):
    """Volatile opaque evidence for one stored value a command may bind."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command_id: CommandId
    name: str
    revision: SecretRevision
    binding_identity: SecretBindingId = Field(min_length=1)


@dataclass(frozen=True)
class _Value:
    """One value to store; without plaintext the store generates it."""

    command_id: CommandId
    binding: SecretBindingKey
    plaintext: str | None = field(repr=False)


class _ValuesNotStored(Exception):
    def __init__(self, values: tuple[_Value, ...]) -> None:
        super().__init__("The attempt names values the store does not have yet")
        self.values = values


class SecretValues:
    """The values one write has stored and the ones its commit replaces."""

    def __init__(self, backend: SecretOperationPort) -> None:
        self._backend = backend
        # The thread of a value may end after its caller left.
        self._lock = Lock()
        self._ended = False
        self._stored: dict[_Value, SecretRevision] = {}
        self._replaced: dict[SecretBindingKey, SecretRevision] = {}
        self._bound: Mapping[SecretBindingKey, SecretRevision] | None = None

    def stored(
        self, command_id: CommandId, *fields: tuple[SecretBindingKey, str | None]
    ) -> tuple[SecretRevision, ...]:
        """The revisions of these values, once the store has all of them.

        An attempt asks before its first effect, because it may start again here.
        """

        values = tuple(_Value(command_id, *field) for field in fields)
        missing = tuple(value for value in values if value not in self._stored)
        if missing:
            raise _ValuesNotStored(missing)
        return tuple(self._stored[value] for value in values)

    def replaces(self, binding: SecretBindingKey, revision: SecretRevision) -> None:
        """Name the value that is in force until this write commits."""

        self._replaced[binding] = revision

    def committed(self, bound: Mapping[SecretBindingKey, SecretRevision]) -> None:
        """State what is in force, read after the command of this write settled."""

        self._bound = bound

    def bind_context(
        self,
        record: ContextRecord,
        command_id: CommandId,
        *fields: tuple[str, str | None],
        binding_identity: SecretBindingId | None = None,
    ) -> tuple[PreparedSecretBinding, ...]:
        """Store values for a Context; a name it binds keeps its identity.

        A new name gets ``binding_identity``, or the one its command derives.
        """

        names = tuple(name for name, _value in fields)
        if len(set(names)) != len(names) or any(name != name.strip() for name in names):
            raise ValueError("One command binds each canonical secret name once")
        current = {
            item.name: item.binding_identity
            for item in record.declarations.secret_bindings
        }
        bindings = {name: _context_binding(record, name) for name in names}
        revisions = self.stored(
            command_id, *((bindings[name], value) for name, value in fields)
        )
        for binding, revision in _bound_by(record).items():
            if binding in bindings.values():
                self.replaces(binding, revision)
        return tuple(
            PreparedSecretBinding(
                command_id=command_id,
                name=name,
                revision=revision,
                binding_identity=current.get(
                    SecretName(name),
                    binding_identity
                    or derive_secret_binding_id(command_id, SecretName(name)),
                ),
            )
            for name, revision in zip(names, revisions, strict=True)
        )

    def unbind_context(self, record: ContextRecord, name: str) -> None:
        """Name the value that a Context binds no more once this write commits."""

        binding = _context_binding(record, name)
        revision = _bound_by(record).get(binding)
        if revision is not None:
            self.replaces(binding, revision)

    def committed_context(self, record: ContextRecord) -> None:
        self.committed(_bound_by(record))

    async def _store(self, values: tuple[_Value, ...]) -> None:
        for value in values:
            await off_the_event_loop(partial(self._store_here, value))

    def _store_here(self, value: _Value) -> None:
        revision = (
            self._backend.set_generated(value.command_id, value.binding)
            if value.plaintext is None
            else self._backend.set(value.command_id, value.binding, value.plaintext)
        )
        with self._lock:
            if not self._ended:
                self._stored[value] = revision
                return
        self._backend.release(value.binding, revision)
        self._backend.leave(value.binding, revision)

    async def _delete_what_is_not_bound(self) -> None:
        """Delete what the commit replaced; the hold is given back before."""

        if self._bound is None:
            return
        for binding, revision in self._used():
            if self._bound.get(binding) != revision:
                await off_the_event_loop(
                    partial(self._backend.delete, binding, revision)
                )

    def _used(self) -> tuple[tuple[SecretBindingKey, SecretRevision], ...]:
        return (
            *((value.binding, revision) for value, revision in self._stored.items()),
            *self._replaced.items(),
        )

    def _end(self, *, clean: bool) -> None:
        with self._lock:
            self._ended = True
        for value, revision in self._stored.items():
            self._backend.release(value.binding, revision)
        if not clean:
            for binding, revision in self._used():
                self._backend.leave(binding, revision)


async def write_secrets[T](
    backend: SecretOperationPort,
    hold: Callable[[], AbstractAsyncContextManager[None]],
    attempt: Callable[[SecretValues], Awaitable[T]],
) -> T:
    """Run ``attempt`` under ``hold`` and give the hold back while values are stored."""

    values = SecretValues(backend)
    clean = False
    try:
        while True:
            try:
                async with hold():
                    result = await attempt(values)
            except _ValuesNotStored as missing:
                await values._store(missing.values)
            else:
                # Whoever holds from here on reads the revision now in force.
                await values._delete_what_is_not_bound()
                clean = values._bound is not None
                return result
    finally:
        values._end(clean=clean)


def _context_binding(record: ContextRecord, name: str) -> SecretBindingKey:
    return SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT,
        owner_id=str(record.context_id),
        name=name,
    )


def _bound_by(record: ContextRecord) -> dict[SecretBindingKey, SecretRevision]:
    return {
        _context_binding(record, str(item.name)): item.revision
        for item in record.declarations.secret_bindings
    }


__all__ = ["PreparedSecretBinding", "SecretValues", "write_secrets"]
