"""A demanded provider factory realizes the capabilities admission recorded."""

from typing import Protocol, runtime_checkable

import pytest
from helpers.instance_cache import instance_cache_for_tests
from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.abi.plugin.declaration_document import PluginProviderCallback
from perdura.abi.plugin.provider import (
    ProviderInferenceConfig,
    ProviderModelConfig,
    ProviderSpec,
)
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_context import (
    PluginRuntimeContext as RuntimeContext,
)
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress


@runtime_checkable
class _ProviderFactory(Protocol):
    def __call__(self, ctx: PluginRuntimeContext) -> ProviderSpec: ...


@pytest.mark.parametrize(
    "name",
    ("litellm", "claude-code-provider", "openai-codex-provider"),
)
def test_a_demanded_provider_realizes_its_admitted_capabilities(name: str) -> None:
    sources = canonical_builtin_plugin_packages()
    package = next(package for package in sources if str(package.manifest.name) == name)
    opened = PluginPackageRootStore(instance_cache_for_tests()).open(
        package,
        holds=None,
        available_plugins=frozenset(
            (source.manifest.name, source.manifest.version) for source in sources
        ),
    )
    document, identity = opened.declarations, opened.module
    assert document is not None
    (declaration,) = document.providers
    factory = PLUGIN_MODULE_LOADER.resolve(identity, declaration.factory)
    assert isinstance(factory, _ProviderFactory)
    context = RuntimeContext(
        plugin_name=name,
        instance_key=None,
        implementations=PluginImplementations(
            module_loader=PLUGIN_MODULE_LOADER.load_module
        ).for_package(identity),
        gateway_specs=PluginRegistry(),
        egress_factory=host_configured_egress,
    )

    spec = factory(context)

    assert spec.name == declaration.metadata.name
    assert spec.provider_names == declaration.metadata.provider_names
    assert spec.catalog_provider_names == declaration.metadata.catalog_provider_names
    for capability, admitted in zip(
        spec.capabilities, declaration.metadata.capabilities, strict=True
    ):
        assert capability.provider_name == admitted.provider_name
        assert capability.credential_mode == admitted.credential_mode
        assert capability.wire_protocol == admitted.wire_protocol
        assert (
            frozenset(
                callback
                for callback in PluginProviderCallback
                if getattr(capability, callback.value) is not None
            )
            == admitted.runtime_methods
        )
    provider = spec.catalog_provider_names[0]
    configuration = ProviderInferenceConfig(
        default_model_id="test-model",
        seed=0,
        models={
            "test-model": ProviderModelConfig(
                provider=provider,
                model_name="test-model",
                api_key="test-key",  # pragma: allowlist secret - fixture key
            )
        },
    )
    service = spec.factory(configuration, "test-model")
    assert callable(service.complete)
