"""The released way a Plugin reads a secret answers at once, on the event loop.

``read`` cannot wait. The Host reads what the package may ask for before it
calls the package, away from the event loop, and only for a package that took a
way to the store.
"""

from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.waiting_secret_store import WaitingReads
from perdura.abi.plugin.context import PluginRuntimeContext as PluginContextPort
from perdura.abi.plugin.context import PluginSecretService
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.plugin_host.deferred_bindings import DeferredRuntime
from perdura.app.plugin_host.host_services import SetupPluginSecretService
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_context import PluginRuntimeContext
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.secret_reads import SecretStoreDidNotAnswer
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.primitive.identities import (
    CommandId,
    PluginContentDigest,
    PluginName,
    SecretBindingId,
    SecretName,
)

pytestmark = pytest.mark.anyio

_NAME = "API_KEY"


class _InstanceSecrets:
    """One bound Instance secret in a real store."""

    def __init__(self, root: Path) -> None:
        self._backend = SecretOperationBackend(LocalSecretBackend(root / "s.json"))
        self._key = SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE, owner_id="local", name=_NAME
        )
        self._revision = self._backend.set(CommandId("set"), self._key, "plugin-value")

    def resolve_secret_value(self, name: str | None) -> str | None:
        return (
            self._backend.resolve(self._key, self._revision) if name == _NAME else None
        )

    def secret_configured(self, name: str) -> bool:
        return name == _NAME

    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
        return {
            _NAME: SecretBindingMetadata(
                name=SecretName(_NAME),
                owner=IMProfileOwner.instance(),
                binding_identity=SecretBindingId("bound"),
            )
        }


class _Driver:
    def __init__(self, read: Callable[[], str]) -> None:
        self.read = read


def _runtime(
    root: Path, factory: Callable[[PluginContextPort], _Driver]
) -> DeferredRuntime[_Driver]:
    package = PluginModulePackage(
        name=PluginName("foreign"),
        content_digest=PluginContentDigest("a" * 64),
        root=root,
    )
    return DeferredRuntime(
        package,
        PluginCallableReference(module="foreign", attribute="build"),
        PluginRuntimeContext(
            plugin_name="foreign",
            instance_key=None,
            implementations=PluginImplementations(
                module_loader=PLUGIN_MODULE_LOADER.load_module
            ).for_package(package),
            gateway_specs=PluginRegistry(),
            secret_service=SetupPluginSecretService(_InstanceSecrets(root)),
        ),
        _Driver,
        lambda _package, _reference: factory,
    )


def _reads_when_called(context: PluginContextPort) -> _Driver:
    secrets: PluginSecretService = context.secrets
    return _Driver(lambda: secrets.read(_NAME))


def _reads_when_built(context: PluginContextPort) -> _Driver:
    value = context.secrets.read(_NAME)
    return _Driver(lambda: value)


@pytest.mark.parametrize("factory", [_reads_when_called, _reads_when_built])
async def test_a_released_plugin_reads_its_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[[PluginContextPort], _Driver],
) -> None:
    runtime = _runtime(tmp_path, factory)
    store = WaitingReads(monkeypatch, "plugin-value")
    store.released.set()
    for _call in range(2):
        async with runtime.entered() as driver:
            assert driver.read() == "plugin-value"
    assert store.on_loop == 0


async def test_nothing_is_read_for_a_plugin_that_took_no_way_to_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(tmp_path, lambda _context: _Driver(lambda: "no secret"))
    store = WaitingReads(monkeypatch, "plugin-value")
    async with runtime.entered() as driver:
        assert driver.read() == "no secret"
    assert not store.asked.is_set()


async def test_a_plugin_reads_its_secret_outside_a_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _runtime(tmp_path, _reads_when_called).entered() as driver:
        pass
    store = WaitingReads(monkeypatch, "plugin-value")
    store.released.set()
    assert driver.read() == "plugin-value"
    assert store.on_loop == 0


async def test_a_read_outside_a_call_gives_up_and_says_how(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _runtime(tmp_path, _reads_when_called).entered() as driver:
        pass
    store = WaitingReads(monkeypatch, "plugin-value")
    try:
        with pytest.raises(SecretStoreDidNotAnswer, match="worker thread"):
            driver.read()
    finally:
        store.released.set()
    assert store.on_loop == 0
