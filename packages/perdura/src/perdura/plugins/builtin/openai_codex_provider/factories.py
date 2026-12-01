"""Codex provider callbacks bound to their runtime's egress owner."""

from functools import partial

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.abi.plugin.provider import (
    ProviderAuthSource,
    ProviderAuthStatus,
    ProviderCapability,
    ProviderLoginStatus,
    ProviderSpec,
)
from perdura.plugins.builtin.openai_codex_provider.account_usage import (
    fetch_codex_account_usage,
)
from perdura.plugins.builtin.openai_codex_provider.auth_state import codex_auth_state
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    default_codex_auth_file,
    resolve_codex_credentials,
)
from perdura.plugins.builtin.openai_codex_provider.metadata import METADATA
from perdura.plugins.builtin.openai_codex_provider.model_discovery import (
    list_codex_models,
)
from perdura.plugins.builtin.openai_codex_provider.search import (
    openai_codex_search,
    prepare_openai_codex_search_credentials,
    prepare_openai_codex_search_route,
)
from perdura.plugins.builtin.openai_codex_provider.service import build_codex_service


def _auth_status() -> ProviderAuthStatus:
    return ProviderAuthStatus(
        auth_file_path=str(default_codex_auth_file()),
        auth_source=ProviderAuthSource.FILE,
        login_status=(
            ProviderLoginStatus.LOGGED_IN
            if resolve_codex_credentials().access_token is not None
            else ProviderLoginStatus.LOGGED_OUT
        ),
    )


def build_provider(ctx: PluginRuntimeContext) -> ProviderSpec:
    capability = ProviderCapability.model_validate(
        {
            **METADATA.capabilities[0].model_dump(exclude={"runtime_methods"}),
            "account_usage_fetcher": partial(fetch_codex_account_usage, ctx.egress),
            "model_lister": partial(list_codex_models, ctx.egress),
            "auth_status_provider": _auth_status,
            "auth_state_resolver": codex_auth_state,
            "search_executor": openai_codex_search,
            "search_route_preparer": prepare_openai_codex_search_route,
            "search_credential_preparer": prepare_openai_codex_search_credentials,
        }
    )
    return ProviderSpec.model_validate(
        {
            **METADATA.model_dump(
                exclude={"capabilities", "sandbox_env_mutator", "implementations"}
            ),
            "capabilities": (capability,),
            "factory": partial(build_codex_service, ctx.egress),
        }
    )
