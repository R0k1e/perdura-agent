"""Values are deleted only after every owner that could name them was read."""

from hashlib import sha256
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import anyio
import pytest
from helpers.instance_state import build_empty_instance_state
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.stored_secret import stored_secret
from helpers.waiting_secret_store import reached
from loguru import logger
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.unreferenced_secrets import delete_unreferenced_secrets_once
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import ContextId, SecretRevision

pytestmark = pytest.mark.anyio


def _entry(phase: ContextProvisioningPhase, *bindings: object, profile=None):
    return SimpleNamespace(
        phase=phase,
        intent=SimpleNamespace(
            context_id=ContextId("owner"),
            creation_preparation=None
            if profile is None
            else SimpleNamespace(profile=SimpleNamespace(revision=profile)),
            initial_declarations=SimpleNamespace(secret_bindings=bindings),
        ),
    )


class _Contexts:
    def __init__(self, *bindings: object, readable: bool = True) -> None:
        self.bindings, self.readable = bindings, readable

    async def now(self, context_id: ContextId):
        if not self.readable:
            raise RuntimeError("unreadable owner of fake-kept-value")
        return SimpleNamespace(
            record=SimpleNamespace(
                declarations=SimpleNamespace(secret_bindings=self.bindings)
            )
        )


def _store(root: Path) -> LocalSecretBackend:
    return LocalSecretBackend(root / "secrets.json")


def _legacy(owner_kind: SecretBindingOwnerKind, owner: str, name: str, revision: str):
    """The name the retired backend gave a value under its random revision."""
    digest = sha256("\x00".join((owner_kind.value, owner, name)).encode()).hexdigest()
    return f"perdura-operation:{owner_kind.value}:{digest}:{revision}"


async def _run(root: Path, entries: tuple[object, ...], contexts: _Contexts) -> None:
    state = build_empty_instance_state()
    await delete_unreferenced_secrets_once(
        SecretOperationBackend(_store(root)),
        instance=SimpleNamespace(
            state=SimpleNamespace(
                contexts=SimpleNamespace(entries=entries), settings=state.settings
            )
        ),
        contexts=contexts,
        retired_receipts=root / "operations.json",
    )


async def test_values_of_the_retired_backend_resolve_and_its_leftovers_go(
    tmp_path: Path,
) -> None:
    context = SecretBindingOwnerKind.CONTEXT
    instance = SecretBindingOwnerKind.INSTANCE
    store = _store(tmp_path)
    store.set(_legacy(context, "owner", "API_KEY", "bound"), "fake-bound")
    store.set(_legacy(context, "owner", "API_KEY", "replaced"), "fake-replaced")
    store.set(
        _legacy(instance, "local", "context-creation-profile:owner", "made"),
        "fake-profile",
    )
    store.set(_legacy(instance, "local", "REMOVED", "gone"), "fake-removed")
    (tmp_path / "operations.json").write_text("{}")

    await _run(
        tmp_path,
        (_entry(ContextProvisioningPhase.READY, profile=SecretRevision("made")),),
        _Contexts(SimpleNamespace(name="API_KEY", revision=SecretRevision("bound"))),
    )

    assert {store.get(name) for name in store.list_names()} == {
        "fake-bound",
        "fake-profile",
    }
    assert (
        await stored_secret(
            SecretOperationBackend(store),
            SecretBindingKey(owner_kind=context, owner_id="owner", name="API_KEY"),
            SecretRevision("bound"),
        )
    ) == "fake-bound"
    assert not (tmp_path / "operations.json").exists()


async def test_an_unacknowledged_context_keeps_its_first_declarations(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    name = _legacy(SecretBindingOwnerKind.CONTEXT, "owner", "API_KEY", "first")
    store.set(name, "fake-first")
    entry = _entry(
        ContextProvisioningPhase.INTENT,
        SimpleNamespace(name="API_KEY", revision=SecretRevision("first")),
    )
    await _run(tmp_path, (entry,), _Contexts(readable=False))
    assert store.get(name) == "fake-first"


async def test_an_unreadable_context_keeps_every_value(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.set(
        _legacy(SecretBindingOwnerKind.CONTEXT, "owner", "API_KEY", "x"),
        "fake-kept-value",
    )
    logged: list[str] = []
    sink = logger.add(logged.append, format="{message} {exception}")
    try:
        await _run(
            tmp_path,
            (_entry(ContextProvisioningPhase.READY),),
            _Contexts(readable=False),
        )
    finally:
        logger.remove(sink)
    assert len(store.list_names()) == 1
    assert "failure=RuntimeError" in "".join(logged)
    assert "fake-kept-value" not in "".join(logged)


async def test_a_store_that_waits_does_not_hold_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path).set("fake-name", "fake-value")
    asked, released = Event(), Event()
    names = LocalSecretBackend.list_names

    def waited(store: LocalSecretBackend):
        asked.set()
        released.wait()
        return names(store)

    monkeypatch.setattr(LocalSecretBackend, "list_names", waited)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as host:
                host.start_soon(_run, tmp_path, (), _Contexts())
                await reached(asked)
                host.cancel_scope.cancel()
        assert not released.is_set()
    finally:
        released.set()
