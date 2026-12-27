"""Stand-ins for a keychain that answers only after a person did."""

from threading import Event, get_ident

import anyio
import pytest
from anyio import from_thread
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.secret_operations import SecretBindingKey
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.primitive.identities import SecretRevision

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


class WaitingStore:
    """Takes a value that contains ``word`` only once released."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, word: str) -> None:
        self.asked, self.released, self.taken = Event(), Event(), Event()
        write = LocalSecretBackend.set

        def waited(store: LocalSecretBackend, name: str, value: str) -> None:
            if word in value:
                self.asked.set()
                self.released.wait()
            write(store, name, value)
            if word in value:
                self.taken.set()

        monkeypatch.setattr(LocalSecretBackend, "set", waited)

    @staticmethod
    async def reaches(moment: Event) -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not moment.is_set():
                await anyio.sleep(0.01)


def store_needs_the_admission(
    monkeypatch: pytest.MonkeyPatch, coordinator: ContextAdmissionCoordinator
) -> list[str]:
    """Each call off the event loop first takes the admission another Agent needs.

    A caller that holds it while the store answers never gets an answer.
    """

    taken: list[str] = []

    async def take(call: str) -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with coordinator.hold():
                taken.append(call)

    loop_thread = get_ident()
    read, write, delete = (
        LocalSecretBackend.get,
        LocalSecretBackend.set,
        LocalSecretBackend.delete,
    )

    def was_read(store: LocalSecretBackend, name: str) -> str | None:
        if get_ident() != loop_thread:
            from_thread.run(take, "get")
        return read(store, name)

    def written(store: LocalSecretBackend, name: str, value: str) -> None:
        from_thread.run(take, "set")
        write(store, name, value)

    def deleted(store: LocalSecretBackend, name: str) -> None:
        from_thread.run(take, "delete")
        delete(store, name)

    monkeypatch.setattr(LocalSecretBackend, "get", was_read)
    monkeypatch.setattr(LocalSecretBackend, "set", written)
    monkeypatch.setattr(LocalSecretBackend, "delete", deleted)
    return taken


def left_behind(
    backend: SecretOperationBackend,
) -> list[tuple[SecretBindingKey, SecretRevision]]:
    """Take what writes left for the owner of the store."""

    left = []
    while (value := backend.next_left()) is not None:
        left.append(value)
    return left


__all__ = ["WaitingStore", "left_behind", "store_needs_the_admission"]
