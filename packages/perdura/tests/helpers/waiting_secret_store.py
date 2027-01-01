"""Stand-ins for a keychain that answers only after a person did."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, get_ident

import anyio
import httpx
import pytest
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.secret_operations import SecretBindingKey
from perdura.app.startup_recovery import RECOVERY_OPENING_SECONDS
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    REVISION_KEY_NAME,
    SecretOperationBackend,
)
from perdura.primitive.identities import SecretRevision

from helpers.held_loop_clock import held_loop_clock, settle_without_elapsed_time
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


async def reached(moment: Event) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not moment.is_set():
            await anyio.sleep(0.01)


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


class WaitingReads:
    """Gives a value that contains ``word`` only once released.

    It is made on the event loop, which it never holds longer than
    ``LOOP_HELD_SECONDS``: a read on that thread is counted in ``on_loop``.
    """

    LOOP_HELD_SECONDS = 1.0

    def __init__(self, monkeypatch: pytest.MonkeyPatch, word: str) -> None:
        self.asked, self.released, self.given = Event(), Event(), Event()
        self.on_loop = 0
        loop_thread = get_ident()
        read = LocalSecretBackend.get

        def waited(store: LocalSecretBackend, name: str) -> str | None:
            value = read(store, name)
            if value is None or word not in value:
                return value
            self.asked.set()
            if get_ident() == loop_thread:
                self.on_loop += 1
                self.released.wait(self.LOOP_HELD_SECONDS)
            else:
                self.released.wait()
            self.given.set()
            return value

        monkeypatch.setattr(LocalSecretBackend, "get", waited)


@asynccontextmanager
async def restart_while_waiting(
    root: Path, store: WaitingReads
) -> AsyncIterator[LaneHost]:
    """Let the opener's wait expire while the store still holds the answer."""
    ready = asyncio.Event()
    leave = asyncio.Event()
    opened: list[LaneHost] = []

    async def serve() -> None:
        async with open_lane_host(root) as host:
            opened.append(host)
            ready.set()
            await leave.wait()

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(serve)
            await reached(store.asked)
            with held_loop_clock() as clock:
                clock.advance(RECOVERY_OPENING_SECONDS)
                await settle_without_elapsed_time(ready.wait())
            assert not store.given.is_set()
            assert store.on_loop == 0
            yield opened[0]
            leave.set()
    finally:
        store.released.set()


class LockedStore:
    """Answers nothing, neither a read nor a write, until released.

    It is made on the event loop, which it never holds: a call on that thread
    is counted in ``on_loop`` and answered.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.read, self.written, self.released = Event(), Event(), Event()
        self.on_loop = 0
        loop_thread = get_ident()

        def wait(asked: Event) -> None:
            asked.set()
            if get_ident() == loop_thread:
                self.on_loop += 1
            else:
                self.released.wait()

        get, listed, put, delete = (
            LocalSecretBackend.get,
            LocalSecretBackend.list_names,
            LocalSecretBackend.set,
            LocalSecretBackend.delete,
        )

        def was_read(store: LocalSecretBackend, name: str) -> str | None:
            # A write first reads the key of its revisions.
            wait(self.written if name == REVISION_KEY_NAME else self.read)
            return get(store, name)

        def was_listed(store: LocalSecretBackend) -> list[str]:
            wait(self.read)
            return listed(store)

        def was_written(store: LocalSecretBackend, name: str, value: str) -> None:
            wait(self.written)
            put(store, name, value)

        def was_deleted(store: LocalSecretBackend, name: str) -> None:
            wait(self.written)
            delete(store, name)

        monkeypatch.setattr(LocalSecretBackend, "get", was_read)
        monkeypatch.setattr(LocalSecretBackend, "list_names", was_listed)
        monkeypatch.setattr(LocalSecretBackend, "set", was_written)
        monkeypatch.setattr(LocalSecretBackend, "delete", was_deleted)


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
    loop = asyncio.get_running_loop()

    def needed(call: str) -> None:
        asyncio.run_coroutine_threadsafe(take(call), loop).result()

    read, write, delete = (
        LocalSecretBackend.get,
        LocalSecretBackend.set,
        LocalSecretBackend.delete,
    )

    def was_read(store: LocalSecretBackend, name: str) -> str | None:
        if get_ident() != loop_thread:
            needed("get")
        return read(store, name)

    def written(store: LocalSecretBackend, name: str, value: str) -> None:
        needed("set")
        write(store, name, value)

    def deleted(store: LocalSecretBackend, name: str) -> None:
        needed("delete")
        delete(store, name)

    monkeypatch.setattr(LocalSecretBackend, "get", was_read)
    monkeypatch.setattr(LocalSecretBackend, "set", written)
    monkeypatch.setattr(LocalSecretBackend, "delete", deleted)
    return taken


async def page_showing(http: httpx.AsyncClient, path: str, text: str) -> str:
    """The page once it shows ``text``; a store that is slow withholds it first."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            page = await http.get(path)
            assert page.status_code == 200, page.text
            if text in page.text:
                return page.text
            await anyio.sleep(0.05)


def left_behind(
    backend: SecretOperationBackend,
) -> list[tuple[SecretBindingKey, SecretRevision]]:
    """Take what writes left for the owner of the store."""

    left = []
    while (value := backend.next_left()) is not None:
        left.append(value)
    return left


__all__ = [
    "LockedStore",
    "WaitingReads",
    "WaitingStore",
    "left_behind",
    "page_showing",
    "reached",
    "restart_while_waiting",
    "store_needs_the_admission",
]
