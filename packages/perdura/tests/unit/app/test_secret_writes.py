"""A stored value is bound by the command that needed it, or deleted."""

import subprocess
import sys
import textwrap
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import anyio
import keyring
import pytest
from anyio import to_thread
from helpers.context_plugin_services import _harness
from helpers.stored_secret import stored_secret
from helpers.waiting_secret_store import (
    WaitingStore,
    left_behind,
    reached,
    store_needs_the_admission,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.app.context_secret_writes import (
    ContextSecretWriter,
    PersonalContextSecrets,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.secret_writes import SecretValues, write_secrets
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.persistence.security.secrets import keyring_backend
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.keyring_backend import (
    KeyringSecretBackend,
)
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.unreferenced_secrets import delete_left_secrets
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    RuntimeComponentId,
    SecretName,
    SecretRevision,
)

pytestmark = pytest.mark.anyio

_BINDING = SecretBindingKey(
    owner_kind=SecretBindingOwnerKind.INSTANCE, owner_id="local", name="API_KEY"
)
_COMMAND = CommandId("one-command")


class _Instance:
    """Committed Instance state that names at most one revision."""

    def __init__(self) -> None:
        self.bound: SecretRevision | None = None
        self.reads = 0

    @property
    def state(self) -> SimpleNamespace:
        self.reads += 1
        return SimpleNamespace(
            contexts=SimpleNamespace(entries=()),
            settings=SimpleNamespace(
                secret_bindings=()
                if self.bound is None
                else (SimpleNamespace(name="API_KEY", revision=self.bound),)
            ),
        )


def _backend(root: Path) -> SecretOperationBackend:
    return SecretOperationBackend(LocalSecretBackend(root / "secrets.json"))


async def _until(condition) -> None:
    with anyio.fail_after(30):
        while not condition():
            await anyio.sleep(0.01)


async def test_the_owner_of_the_store_deletes_only_what_state_does_not_name(
    tmp_path: Path,
) -> None:
    backend, instance = _backend(tmp_path), _Instance()

    async def write(value: str, *, commits: bool) -> SecretRevision:
        async def attempt(values: SecretValues) -> SecretRevision:
            (revision,) = values.stored(CommandId(value), (_BINDING, value))
            if commits:
                instance.bound = revision
            # The caller is lost before it can read what was committed.
            raise ConnectionError(revision)

        with pytest.raises(ConnectionError) as lost:
            await write_secrets(backend, nullcontext, attempt)
        return lost.value.args[0]

    async with anyio.create_task_group() as host:
        host.start_soon(
            lambda: delete_left_secrets(backend, instance=instance, contexts=None)
        )
        bound = await write("committed-fake-value", commits=True)
        lost = await write("refused-fake-value", commits=False)
        with anyio.fail_after(30):
            while await stored_secret(backend, _BINDING, lost) is not None:
                await anyio.sleep(0)
        assert (await stored_secret(backend, _BINDING, bound)) == "committed-fake-value"
        host.cancel_scope.cancel()


async def test_a_value_another_write_of_the_command_uses_is_kept(
    tmp_path: Path,
) -> None:
    """Two equal requests share one value; the end of one is not its end."""

    backend, instance = _backend(tmp_path), _Instance()
    first_failed, both_stored = anyio.Event(), anyio.Event()

    async def failing(values: SecretValues) -> None:
        values.stored(_COMMAND, (_BINDING, "shared-fake-value"))
        await both_stored.wait()
        raise ConnectionError

    async def committing(values: SecretValues) -> None:
        (revision,) = values.stored(_COMMAND, (_BINDING, "shared-fake-value"))
        both_stored.set()
        await first_failed.wait()
        # The owner of the store looked meanwhile and left the value alone.
        await _until(lambda: backend.next_left() is None)
        instance.bound = revision
        values.committed({_BINDING: revision})

    async with anyio.create_task_group() as host:
        host.start_soon(
            lambda: delete_left_secrets(backend, instance=instance, contexts=None)
        )

        async def fail() -> None:
            with pytest.raises(ConnectionError):
                await write_secrets(backend, nullcontext, failing)
            first_failed.set()

        async with anyio.create_task_group() as writes:
            writes.start_soon(fail)
            writes.start_soon(write_secrets, backend, nullcontext, committing)
        assert instance.bound is not None
        assert (
            await stored_secret(backend, _BINDING, instance.bound)
        ) == "shared-fake-value"
        host.cancel_scope.cancel()


async def test_a_value_used_again_since_it_was_looked_up_is_kept(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    revision = backend.set(_COMMAND, _BINDING, "fake-value")
    assert backend.unused(_BINDING, revision) is None
    backend.release(_BINDING, revision)
    mark = backend.unused(_BINDING, revision)
    assert mark is not None

    backend.set(_COMMAND, _BINDING, "fake-value")
    backend.release(_BINDING, revision)
    backend.delete_unused(_BINDING, revision, mark)
    assert (await stored_secret(backend, _BINDING, revision)) == "fake-value"


async def test_a_store_that_fails_after_it_kept_the_value_leaves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _backend(tmp_path)
    write = LocalSecretBackend.set

    def fails_late(store: LocalSecretBackend, name: str, value: str) -> None:
        write(store, name, value)
        if value == "fake-value":
            raise OSError("The store went away")

    monkeypatch.setattr(LocalSecretBackend, "set", fails_late)

    async def attempt(values: SecretValues) -> None:
        values.stored(_COMMAND, (_BINDING, "fake-value"))

    with pytest.raises(OSError):
        await write_secrets(backend, nullcontext, attempt)
    ((binding, _revision),) = left_behind(backend)
    assert binding == _BINDING


async def test_a_value_stored_after_its_caller_left_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _backend(tmp_path)
    store = WaitingStore(monkeypatch, "fake-value")

    async def attempt(values: SecretValues) -> None:
        values.stored(_COMMAND, (_BINDING, "fake-value"))

    try:
        async with anyio.create_task_group() as group:
            group.start_soon(write_secrets, backend, nullcontext, attempt)
            await reached(store.asked)
            group.cancel_scope.cancel()
        assert left_behind(backend) == []
    finally:
        store.released.set()
    found: list[object] = []
    await _until(lambda: found.extend(left_behind(backend)) or found)


def _writer(
    runtime, backend: SecretOperationBackend, personal: ContextId
) -> ContextSecretWriter:
    class Contexts:
        async def now(self, context_id):
            return runtime.states[context_id]

        async def submit_held(self, context_id, command, *, deadline):
            return await runtime.commit(context_id, command)

        def new_deadline(self):
            return LocalDeadline(monotonic_at=anyio.current_time() + 30)

    contexts = Contexts()
    return ContextSecretWriter(
        instance=SimpleNamespace(
            state=SimpleNamespace(
                contexts=SimpleNamespace(personal_context_id=personal)
            ),
            command_time=runtime.command_time,
        ),
        contexts=contexts,
        commands=contexts,
        settings=SettingsUseCases(backend, None),
        component=RuntimeComponentId("mcp-oauth"),
    )


async def test_a_disabled_name_keeps_no_value(tmp_path: Path) -> None:
    _service, runtime, backend, _materializer = _harness(tmp_path)
    leaf = ContextId("leaf")
    writer = _writer(runtime, backend, leaf)

    async def change(name: str, value: str | None, command: str) -> None:
        async def attempt(values: SecretValues) -> None:
            await writer.change_held(
                runtime.states[leaf],
                values,
                name=SecretName(name),
                value=value,
                command_id=CommandId(command),
            )

        await writer.settings.write_context_secrets(runtime.coordinator.hold, attempt)

    await change("ended", "ended-fake-value", "first")
    await change("other", "other-fake-value", "second")
    bound = {
        item.name: item.revision
        for item in runtime.states[leaf].record.declarations.secret_bindings
    }
    await change("ended", None, "end")

    (kept,) = runtime.states[leaf].record.declarations.secret_bindings
    assert kept.name == "other"
    held = {
        name: await stored_secret(
            backend,
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT, owner_id="leaf", name=name
            ),
            revision,
        )
        for name, revision in bound.items()
    }
    assert held == {"ended": None, "other": "other-fake-value"}
    # A name that has no value may be disabled too.
    await change("never-bound", None, "again")
    assert left_behind(backend) == []


async def test_a_personal_secret_is_written_while_others_have_the_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _service, runtime, backend, _materializer = _harness(tmp_path)
    leaf = ContextId("leaf")

    secrets = PersonalContextSecrets(
        coordinator=runtime.coordinator,
        writer=_writer(runtime, backend, leaf),
        configurations=runtime.queries,
    )
    taken = store_needs_the_admission(monkeypatch, runtime.coordinator)
    await secrets.store("token", "first-fake-value", CommandId("first"))
    await secrets.store("token", "second-fake-value", CommandId("second"))

    assert {"set", "delete"} <= set(taken)
    (bound,) = runtime.states[leaf].record.declarations.secret_bindings
    assert bound.name == SecretName("token")
    address = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT, owner_id="leaf", name="token"
    )
    assert (
        await stored_secret(backend, address, bound.revision)
    ) == "second-fake-value"


async def test_a_keyring_value_is_listed_before_it_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Host killed between the two leaves a name, never a value nobody finds."""

    monkeypatch.setattr(keyring_backend, "keyring_available", lambda: True)
    listed: list[list[str]] = []
    store = KeyringSecretBackend(tmp_path / "index.json")
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda _service, _name, _value: listed.append(store.list_names()),
    )
    store.set("name", "fake-value")
    assert listed == [["name"]]


@pytest.mark.parametrize("held", ["write", "replaced", "left"])
async def test_the_process_ends_while_the_store_still_holds(held: str) -> None:
    program = """
        import sys
        import threading
        from contextlib import nullcontext
        from types import SimpleNamespace

        import anyio
        from perdura.app.secret_operations import (
            SecretBindingKey,
            SecretBindingOwnerKind,
        )
        from perdura.app.secret_writes import write_secrets
        from perdura.infra.persistence.security.secrets.operation_backend import (
            SecretOperationBackend,
        )
        from perdura.infra.runtime.unreferenced_secrets import delete_left_secrets
        from perdura.primitive.identities import CommandId, SecretRevision

        held = sys.argv[1]
        asked = threading.Event()
        binding = SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE, owner_id="local", name="KEY"
        )
        instance = SimpleNamespace(
            state=SimpleNamespace(
                contexts=SimpleNamespace(entries=()),
                settings=SimpleNamespace(secret_bindings=()),
            )
        )

        def wait():
            asked.set()
            threading.Event().wait()

        class Store(dict):
            def list_names(self):
                return list(self)

            def set(self, name, value):
                if held == "write":
                    wait()
                self[name] = value

            def delete(self, name):
                wait()

        async def attempt(values):
            (revision,) = values.stored(CommandId("one"), (binding, "fake-value"))
            if held == "left":
                raise ConnectionError
            values.replaces(binding, SecretRevision("replaced"))
            values.committed({binding: revision})

        async def write(backend):
            try:
                await write_secrets(backend, nullcontext, attempt)
            except ConnectionError:
                pass

        async def main():
            backend = SecretOperationBackend(Store())
            async with anyio.create_task_group() as group:
                group.start_soon(
                    lambda: delete_left_secrets(
                        backend, instance=instance, contexts=None
                    )
                )
                group.start_soon(write, backend)
                while not asked.is_set():
                    await anyio.sleep(0.01)
                group.cancel_scope.cancel()
            print("ended")

        anyio.run(main)
    """
    ended = await to_thread.run_sync(
        partial(
            subprocess.run,
            [sys.executable, "-c", textwrap.dedent(program), held],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    )
    assert ended.stdout.strip() == "ended"
