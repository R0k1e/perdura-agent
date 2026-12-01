"""Static OpenAI Codex subscription provider facts."""

from perdura.abi.plugin.declaration_document import (
    PluginProviderCallback,
    PluginProviderCapabilityMetadata,
    PluginProviderMetadata,
)
from perdura.abi.plugin.provider import (
    AccountUsageAccessMode,
    ProviderCredentialMode,
    WireProtocol,
)
from perdura.plugins.builtin.openai_codex_provider.capabilities import (
    CODEX_MEDIA_CAPABILITIES,
)
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER

METADATA = PluginProviderMetadata(
    name="openai_codex",
    provider_names=(OPENAI_CODEX_PROVIDER,),
    catalog_provider_names=(OPENAI_CODEX_PROVIDER,),
    capabilities=(
        PluginProviderCapabilityMetadata(
            provider_name=OPENAI_CODEX_PROVIDER,
            credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
            auth_label="Codex subscription",
            auth_copy="This provider is configured through a local subscription login.",
            requires_api_key=False,
            accepts_auth_file=True,
            account_usage_access_mode=AccountUsageAccessMode.LOCAL_SUBSCRIPTION,
            runtime_methods=frozenset(
                {
                    PluginProviderCallback.ACCOUNT_USAGE_FETCHER,
                    PluginProviderCallback.MODEL_LISTER,
                    PluginProviderCallback.AUTH_STATUS_PROVIDER,
                    PluginProviderCallback.AUTH_STATE_RESOLVER,
                    PluginProviderCallback.SEARCH_EXECUTOR,
                    PluginProviderCallback.SEARCH_ROUTE_PREPARER,
                    PluginProviderCallback.SEARCH_CREDENTIAL_PREPARER,
                }
            ),
            login_hint="Log in to Codex in a terminal with `codex login`, then retry.",
            quick_setup_hint=(
                "Run `codex login`, then configure openai-codex in "
                "dashboard setup or with `perdura provider set --protocol "
                "openai-codex --model <model> --default`."
            ),
            media_capabilities=CODEX_MEDIA_CAPABILITIES,
            supports_prompt_cache=True,
            supports_custom_base_url=True,
            supports_non_streaming=True,
            equivalent_api_provider="openai",
            wire_protocol=WireProtocol.OPENAI_RESPONSES,
            search_protocol=WireProtocol.OPENAI_RESPONSES,
            debug_default_base_url="https://chatgpt.com/backend-api/codex",
        ),
    ),
    description="ChatGPT Codex subscription transport for agent inference.",
)
