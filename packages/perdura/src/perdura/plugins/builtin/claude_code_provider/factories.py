"""Claude Code provider callbacks bound to their runtime's egress owner."""

from functools import partial

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.provider import (
    ILLMService,
    ProviderAuthStatus,
    ProviderCapability,
    ProviderInferenceConfig,
    ProviderLoginStatus,
    ProviderModelListRequest,
    ProviderModelListResult,
    ProviderModelOption,
    ProviderSpec,
)
from perdura.plugins.builtin.claude_code_provider.account_usage import (
    fetch_claude_code_account_usage,
)
from perdura.plugins.builtin.claude_code_provider.auth_state import (
    claude_code_auth_state,
)
from perdura.plugins.builtin.claude_code_provider.credentials import (
    CLAUDE_CREDENTIALS_PATH,
    ClaudeCodeCredentialResolver,
    default_claude_code_login_source,
    resolve_claude_code_token,
)
from perdura.plugins.builtin.claude_code_provider.metadata import METADATA
from perdura.plugins.builtin.claude_code_provider.model_discovery import (
    list_claude_code_models,
)
from perdura.plugins.builtin.claude_code_provider.search import (
    claude_code_search,
    prepare_claude_code_search_credentials,
    prepare_claude_code_search_route,
)
from perdura.plugins.builtin.claude_code_provider.service import (
    ClaudeCodeSubscriptionService,
    HttpxClaudeCodeMessagesClient,
)


def _auth_status() -> ProviderAuthStatus:
    return ProviderAuthStatus(
        auth_file_path=str(CLAUDE_CREDENTIALS_PATH.expanduser()),
        auth_source=default_claude_code_login_source(),
        login_status=(
            ProviderLoginStatus.LOGGED_IN
            if resolve_claude_code_token() is not None
            else ProviderLoginStatus.LOGGED_OUT
        ),
    )


def _build_service(
    egress: HostConfiguredEgressFactory,
    credentials: ClaudeCodeCredentialResolver,
    models: dict[str, ProviderModelOption],
    config: ProviderInferenceConfig,
    model_name: str,
) -> ILLMService:
    return ClaudeCodeSubscriptionService(
        config,
        model_name,
        http_client=HttpxClaudeCodeMessagesClient(egress),
        credentials=credentials,
        model_option=models.get(config.models[model_name].model_name),
    )


def build_provider(ctx: PluginRuntimeContext) -> ProviderSpec:
    credentials = ClaudeCodeCredentialResolver()
    models: dict[str, ProviderModelOption] = {}

    def list_models(request: ProviderModelListRequest) -> ProviderModelListResult:
        result = list_claude_code_models(ctx.egress, request, credentials=credentials)
        models.update((option.model_name, option) for option in result.models)
        return result

    capability = ProviderCapability.model_validate(
        {
            **METADATA.capabilities[0].model_dump(exclude={"runtime_methods"}),
            "account_usage_fetcher": partial(
                fetch_claude_code_account_usage, ctx.egress, credentials=credentials
            ),
            "model_lister": list_models,
            "auth_status_provider": _auth_status,
            "auth_state_resolver": claude_code_auth_state,
            "search_executor": partial(claude_code_search, credentials=credentials),
            "search_route_preparer": prepare_claude_code_search_route,
            "search_credential_preparer": partial(
                prepare_claude_code_search_credentials, credentials=credentials
            ),
        }
    )
    return ProviderSpec.model_validate(
        {
            **METADATA.model_dump(
                exclude={"capabilities", "sandbox_env_mutator", "implementations"}
            ),
            "capabilities": (capability,),
            "factory": partial(_build_service, ctx.egress, credentials, models),
        }
    )
