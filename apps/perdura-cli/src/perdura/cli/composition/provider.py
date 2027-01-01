"""Provider command dependencies: the builtin provider registry and smoke tester."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

from perdura.app.config.derive import (
    project_inference_config,
    project_model_settings_view,
)
from perdura.app.config.service import ConfigService
from perdura.app.provider_configuration_service import build_provider_list_result
from perdura.app.secret_reads import with_secrets
from perdura.cli.composition.state_snapshot import read_instance_state
from perdura.cli.context import CliProviderDependencies
from perdura.infra.config.bootstrap_reader import read_merged_final_bootstrap_config
from perdura.infra.config.paths import (
    PerduraPaths,
    default_base_config_path,
    instance_secrets_dir,
)
from perdura.infra.config.sdk_environment import configure_host_sdk_environment
from perdura.infra.config.store import ConfigStore
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
)
from perdura.infra.persistence.security.secrets.factory import build_secret_backend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.declaration_store import (
    PLUGIN_DECLARATIONS_AREA,
    retained_declaration_keys,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    EXTERNAL_CATALOG_AREA,
    MANIFEST_CACHE_KEY,
)
from perdura.infra.plugin.package_root_store import (
    PLUGIN_PACKAGES_AREA,
    PluginPackageRootStore,
)
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.infra.runtime.builtin_plugin_registry import (
    BUILTIN_PROVIDER_PLUGIN_NAMES,
    build_builtin_plugin_registry,
    open_builtin_provider_packages,
)
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.setup.provider_testing import ProviderSmokeTester
from perdura.infra.telemetry.usage_file import (
    append_outside_calls,
    resolve_usage_file_path,
)
from perdura.plugins.builtin.claude_code_provider.metadata import (
    METADATA as CLAUDE_CODE_METADATA,
)
from perdura.plugins.builtin.litellm.metadata import METADATA as LITELLM_METADATA
from perdura.plugins.builtin.openai_codex_provider.metadata import (
    METADATA as OPENAI_CODEX_METADATA,
)

if TYPE_CHECKING:
    from perdura.contracts.dashboard.setup import ProviderTestResponse


@contextmanager
def build_cli_provider_dependencies(
    *,
    paths: PerduraPaths,
) -> Iterator[CliProviderDependencies]:
    configure_host_sdk_environment()
    bootstrap_config = read_merged_final_bootstrap_config(
        default_base_config_path(),
        paths.config_path,
    )
    # Rebuild the committed instance state once, at composition, from the
    # durable log. ConfigService calls this source per secret read from inside
    # the smoke test's event loop (a synchronous callback that cannot open an
    # async context), so a snapshot captured here is both correct for a
    # short-lived provider command and cheap to repeat. It is read before the
    # cache is opened, so a refused read leaves the Instance untouched.
    committed_instance_state = read_instance_state(paths.instance_dir)
    builtin_sources = canonical_builtin_plugin_packages()
    cache_root = instance_cache_root(paths.instance_dir)
    with (
        InstanceCache.open(
            cache_root,
            keep={
                PLUGIN_DECLARATIONS_AREA: retained_declaration_keys(cache_root),
                EXTERNAL_CATALOG_AREA: (MANIFEST_CACHE_KEY,),
                PLUGIN_PACKAGES_AREA: (
                    str(package.content_digest)
                    for package in builtin_sources
                    if str(package.manifest.name) in BUILTIN_PROVIDER_PLUGIN_NAMES
                ),
            },
        ) as instance_cache,
        open_builtin_provider_packages(
            PluginPackageRootStore(instance_cache),
            builtin_sources,
        ) as provider_packages,
    ):
        plugin_registry = build_builtin_plugin_registry(provider_packages)
        secret_backend = SecretOperationBackend(
            build_secret_backend(
                bootstrap_config.runtime.security.secret_backend,
                instance_secrets_dir(paths.instance_dir),
            ),
        )
        config_service = ConfigService(
            bootstrap_config=bootstrap_config,
            storage=ConfigStore(paths),
            secret_backend=secret_backend,
            instance_state=lambda: committed_instance_state,
            plugin_registry=plugin_registry,
        )
        settings = committed_instance_state.settings
        smoke_tester = ProviderSmokeTester(
            plugin_registry=plugin_registry,
            inference_config_reader=lambda: project_inference_config(
                bootstrap=bootstrap_config,
                settings=settings,
            ),
            read_secret_values=config_service.read_secret_values,
            record_calls=partial(
                append_outside_calls, resolve_usage_file_path(paths.instance_dir)
            ),
        )

        async def test_default_model() -> ProviderTestResponse:
            return await smoke_tester.test_saved_default_model(
                project_model_settings_view(settings),
                temperature=settings.temperature,
                secret_values=await with_secrets(config_service.read_secret_values),
            )

        yield CliProviderDependencies(
            configuration=build_provider_list_result(
                plugin_registry, project_model_settings_view(settings)
            ),
            smoke_tester=smoke_tester,
            test_default_model=test_default_model,
        )


__all__ = ["build_cli_provider_dependencies"]


def builtin_protocol_names() -> tuple[str, ...]:
    """Every protocol the builtin provider catalog declares, sorted."""
    return tuple(
        sorted(
            {
                name
                for metadata in (
                    LITELLM_METADATA,
                    OPENAI_CODEX_METADATA,
                    CLAUDE_CODE_METADATA,
                )
                for name in metadata.provider_names
            }
        )
    )
