from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.config.experiment import (
    ExperimentConfig,
)
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
    project_runtime_wiring_config,
)
from perdura.app.config.paths_settings import PathsSettingsView, read_paths_settings
from perdura.app.config.ports import (
    ApplicationPaths,
    ConfigStorage,
)
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
from perdura.contracts.config.sections.secrets import (
    SecretsSettingsView,
)
from perdura.contracts.config.sections.secrets import (
    read_secrets_settings as read_secrets_settings_section,
)
from perdura.contracts.dashboard.settings import ProviderOptionsCatalogView
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.primitive.secrets import SecretBackendKind

if TYPE_CHECKING:
    from perdura.abi.plugin.provider import ProviderCatalog


def resolve_instance_secret_values(
    *,
    backend: SecretOperationPort,
    instance_state: InstanceState,
) -> dict[str, str]:
    """Resolve every committed instance secret to its exact backend revision.

    Instance secrets are keyed by an owner-scoped binding; the authoritative
    plaintext comes from the configured secret backend at the exact revision
    named in committed instance settings. Returns a name-to-plaintext mapping
    over all instance secret bindings.
    """

    resolved: dict[str, str] = {}
    for binding in instance_state.settings.secret_bindings:
        name = str(binding.name)
        key = SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE,
            owner_id=str(LOCAL_INSTANCE_ID),
            name=name,
        )
        value = backend.resolve(key, binding.revision)
        if value is None:
            raise RuntimeError(
                "resolve_instance_secret_values: committed instance secret does "
                "not resolve to its exact backend revision; "
                f"name={name!r} revision={binding.revision!r}"
            )
        resolved[name] = value
    return resolved


def resolve_instance_secret_value(
    *,
    backend: SecretOperationPort,
    instance_state: InstanceState,
    name: str,
) -> str | None:
    """Resolve a single instance secret by name from the owner-scoped store.

    Returns the exact-revision plaintext, or None when the name has no committed
    instance binding.
    """

    normalized_name = name.strip()
    if normalized_name == "":
        return None
    binding = next(
        (
            item
            for item in instance_state.settings.secret_bindings
            if str(item.name) == normalized_name
        ),
        None,
    )
    if binding is None:
        return None
    key = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.INSTANCE,
        owner_id=str(LOCAL_INSTANCE_ID),
        name=normalized_name,
    )
    return backend.resolve(key, binding.revision)


class ConfigService:
    """Persistent config projection over the local Perdura instance config."""

    def __init__(
        self,
        *,
        bootstrap_config: FinalBootstrapConfig,
        storage: ConfigStorage,
        secret_backend: SecretOperationPort,
        instance_state: Callable[[], InstanceState],
        plugin_registry: ProviderCatalog | None = None,
    ) -> None:
        self._bootstrap_config = bootstrap_config
        self.storage = storage
        self._secret_backend = secret_backend
        self._instance_state = instance_state
        self._plugin_registry = plugin_registry

    @property
    def instance_dir(self) -> Path:
        return self.storage.paths.instance_dir

    def plugin_registry(self) -> ProviderCatalog | None:
        return self._plugin_registry

    def require_plugin_registry(self) -> ProviderCatalog:
        plugin_registry = self._plugin_registry
        if plugin_registry is None:
            raise RuntimeError(
                "ConfigService.require_plugin_registry: plugin_registry is required "
                "for this operation"
            )
        return plugin_registry

    def _read_secret_store(self) -> dict[str, str]:
        return resolve_instance_secret_values(
            backend=self._secret_backend,
            instance_state=self._instance_state(),
        )

    def paths(self) -> ApplicationPaths:
        return self.storage.paths

    def provider_options_catalog(self) -> ProviderOptionsCatalogView:
        return ProviderOptionsCatalogView(
            protocol_details=self._options_catalog_registry().list_provider_descriptors(),
        )

    def _options_catalog_registry(self) -> ProviderCatalog:
        return self.require_plugin_registry()

    def read_paths_settings(self) -> PathsSettingsView:
        return read_paths_settings(self.storage)

    def read_secrets_settings(self) -> SecretsSettingsView:
        secrets = self._read_secret_store()
        return read_secrets_settings_section(secrets)

    def read_diagnostics(self) -> tuple[str, ...]:
        return ()

    def bootstrap_config(self) -> ExperimentConfig:
        """Return immutable process wiring without Message-owned runtime settings."""

        return project_runtime_wiring_config(self._bootstrap_config)

    def read_secret_values(self) -> dict[str, str]:
        return self._read_secret_store()

    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
        return {
            str(binding.name): SecretBindingMetadata(
                name=binding.name,
                owner=IMProfileOwner.instance(),
                binding_identity=binding.binding_identity,
            )
            for binding in self._instance_state().settings.secret_bindings
        }

    def resolve_secret_value(self, name: str | None) -> str | None:
        normalized_name = name.strip() if isinstance(name, str) else ""
        if not normalized_name:
            return None
        secret_value = resolve_instance_secret_value(
            backend=self._secret_backend,
            instance_state=self._instance_state(),
            name=normalized_name,
        )
        if secret_value is not None and secret_value.strip():
            return secret_value
        return None

    def secret_configured(self, name: str) -> bool:
        return name in self.read_secret_bindings()

    def secret_backend_kind(self) -> SecretBackendKind:
        return self._bootstrap_config.runtime.security.secret_backend
