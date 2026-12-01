"""Static Claude Code subscription provider facts."""

from perdura.abi.plugin.declaration_document import (
    PluginProviderCallback,
    PluginProviderCapabilityMetadata,
    PluginProviderMetadata,
)
from perdura.abi.plugin.media import MediaPresentationKind, ProviderMediaCapability
from perdura.abi.plugin.provider import (
    AccountUsageAccessMode,
    ProviderCredentialMode,
    WireProtocol,
)
from perdura.plugins.builtin.claude_code_provider.identity import CLAUDE_CODE_PROVIDER

METADATA = PluginProviderMetadata(
    name="claude_code",
    provider_names=(CLAUDE_CODE_PROVIDER,),
    catalog_provider_names=(CLAUDE_CODE_PROVIDER,),
    capabilities=(
        PluginProviderCapabilityMetadata(
            provider_name=CLAUDE_CODE_PROVIDER,
            credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
            auth_label="Claude Code subscription",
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
            login_hint="Log in to Claude Code in a terminal with `claude login`, then retry.",
            quick_setup_hint=(
                "Complete Claude Code local login/setup in a terminal, "
                "then configure claude-code in dashboard setup or with "
                "`perdura provider set --protocol claude-code --model "
                "<model> --default`."
            ),
            equivalent_api_provider="anthropic",
            wire_protocol=WireProtocol.ANTHROPIC_MESSAGES,
            search_protocol=WireProtocol.ANTHROPIC_MESSAGES,
            media_capabilities=(
                ProviderMediaCapability(
                    accepts=("image/*",),
                    input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
                    produces=("text/plain",),
                ),
                ProviderMediaCapability(
                    accepts=("application/pdf",),
                    input_presentations=(MediaPresentationKind.DIRECT_DOCUMENT,),
                    produces=("text/plain",),
                ),
            ),
            supports_non_streaming=True,
        ),
    ),
    description="Claude Code subscription transport for agent inference.",
)
