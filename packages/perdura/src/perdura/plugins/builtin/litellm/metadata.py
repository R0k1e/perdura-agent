"""Static LiteLLM provider facts, without implementation imports."""

from perdura.abi.plugin.declaration_document import (
    PluginProviderCallback,
    PluginProviderCapabilityMetadata,
    PluginProviderMetadata,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.provider import (
    LITELLM_CATALOG_PROVIDER_NAMES,
    LITELLM_PROVIDER_NAMES,
)
from perdura.plugins.builtin.litellm.capabilities import (
    LITELLM_TOKENIZER_LABEL,
    LITELLM_WIRE_PROTOCOL_BY_PROVIDER,
    protocol_default_media_capabilities,
)

METADATA = PluginProviderMetadata(
    name="litellm",
    provider_names=LITELLM_PROVIDER_NAMES,
    catalog_provider_names=LITELLM_CATALOG_PROVIDER_NAMES,
    capabilities=tuple(
        PluginProviderCapabilityMetadata(
            provider_name=name,
            auth_label="API key",
            auth_copy="This provider uses a direct endpoint plus API key.",
            requires_api_key=True,
            accepts_auth_file=False,
            media_capabilities=protocol_default_media_capabilities(name),
            runtime_methods=frozenset(
                {
                    PluginProviderCallback.MEDIA_CAPABILITY_RESOLVER,
                    PluginProviderCallback.MODEL_PRICE_RESOLVER,
                    PluginProviderCallback.SEARCH_EXECUTOR,
                    PluginProviderCallback.SEARCH_ROUTE_PREPARER,
                }
            ),
            supports_prompt_cache=True,
            supports_custom_base_url=True,
            supports_non_streaming=True,
            wire_protocol=protocol,
            search_protocol=protocol,
        )
        for name, protocol in LITELLM_WIRE_PROTOCOL_BY_PROVIDER.items()
    ),
    description="LiteLLM-backed default inference provider family.",
    tokenizer_label=LITELLM_TOKENIZER_LABEL,
    sandbox_env_mutator=True,
    implementations=(
        PluginCallableReference(module="sdk", attribute="load_litellm_sdk"),
    ),
)
