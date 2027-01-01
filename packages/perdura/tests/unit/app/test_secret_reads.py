"""How a use gets values from a store that may wait for a person."""

import subprocess
import sys
import textwrap
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from functools import partial
from pathlib import Path

import anyio
import pytest
from anyio import to_thread
from helpers.waiting_secret_store import WaitingReads, reached
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.secret_reads import (
    SecretReadOnEventLoop,
    keeping_secrets,
    read_secrets,
    secrets_at_hand,
    with_secrets,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.factory import stored_secret_values
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.primitive.identities import CommandId, SecretRevision

pytestmark = pytest.mark.anyio

_KEY = SecretBindingKey(
    owner_kind=SecretBindingOwnerKind.CONTEXT, owner_id="root", name="credential"
)


def _stored(tmp_path: Path, value: str = "waiting") -> Callable[[], str | None]:
    backend = SecretOperationBackend(LocalSecretBackend(tmp_path / "secrets.json"))
    return partial(backend.resolve, _KEY, backend.set(CommandId("set"), _KEY, value))


async def test_a_read_on_the_event_loop_does_not_reach_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _stored(tmp_path)
    store = WaitingReads(monkeypatch, "waiting")
    store.released.set()
    with pytest.raises(SecretReadOnEventLoop):
        read()
    with pytest.raises(SecretReadOnEventLoop):
        stored_secret_values(tmp_path)
    assert not store.asked.is_set()
    assert await to_thread.run_sync(read) == "waiting"
    assert await with_secrets(read) == "waiting"
    with pytest.raises(SecretReadOnEventLoop):
        read()


async def test_an_attempt_gives_its_hold_back_and_checks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _stored(tmp_path)
    store = WaitingReads(monkeypatch, "waiting")
    lock = anyio.Lock()
    allowed = True
    effects: list[str | None] = []

    @asynccontextmanager
    async def hold() -> AsyncIterator[None]:
        async with lock:
            yield

    async def attempt() -> None:
        if not allowed:
            raise PermissionError("forbidden by now")
        effects.append(read())

    async def used() -> None:
        with pytest.raises(PermissionError, match="forbidden by now"):
            await read_secrets(hold, attempt)

    async with anyio.create_task_group() as group:
        group.start_soon(used)
        await reached(store.asked)
        async with lock:
            allowed = False
        store.released.set()
    assert effects == []
    assert store.on_loop == 0


async def test_a_reader_that_left_keeps_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _stored(tmp_path)
    store = WaitingReads(monkeypatch, "waiting")
    try:
        async with anyio.create_task_group() as group:
            group.start_soon(with_secrets, read)
            await reached(store.asked)
            group.cancel_scope.cancel()
        assert not store.given.is_set()
    finally:
        store.released.set()
    await reached(store.given)
    with pytest.raises(SecretReadOnEventLoop):
        read()


async def test_a_failed_read_is_met_where_the_use_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _stored(tmp_path)

    def locked(_store: LocalSecretBackend, _name: str) -> str | None:
        raise OSError("the keychain stays locked")

    monkeypatch.setattr(LocalSecretBackend, "get", locked)

    async def attempt() -> str:
        try:
            read()
        except OSError as error:
            return str(error)
        return "read"

    assert await read_secrets(nullcontext, attempt) == "the keychain stays locked"
    async with secrets_at_hand(read):
        assert await attempt() == "the keychain stays locked"


async def test_what_is_at_hand_ends_with_its_use(tmp_path: Path) -> None:
    read = _stored(tmp_path)

    async def use() -> str | None:
        return read()

    async with secrets_at_hand(read):
        assert await use() == "waiting"
        later = keeping_secrets(use)
    with pytest.raises(SecretReadOnEventLoop):
        await use()
    assert await later() == "waiting"
    with pytest.raises(SecretReadOnEventLoop):
        await use()


async def test_an_absent_value_is_read_once(tmp_path: Path) -> None:
    backend = SecretOperationBackend(LocalSecretBackend(tmp_path / "secrets.json"))
    assert (
        await with_secrets(partial(backend.resolve, _KEY, SecretRevision("none")))
        is None
    )


async def test_the_process_ends_while_a_read_still_waits() -> None:
    program = """
        import threading
        import anyio
        from perdura.app.secret_reads import from_store, with_secrets

        async def main():
            asked = threading.Event()
            def read():
                asked.set()
                threading.Event().wait()
                return ()
            async with anyio.create_task_group() as group:
                group.start_soon(with_secrets, lambda: from_store("key", read))
                while not asked.is_set():
                    await anyio.sleep(0.01)
                group.cancel_scope.cancel()
            print("ended")

        anyio.run(main)
    """
    ended = await to_thread.run_sync(
        partial(
            subprocess.run,
            [sys.executable, "-c", textwrap.dedent(program)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    )
    assert ended.stdout.strip() == "ended"
