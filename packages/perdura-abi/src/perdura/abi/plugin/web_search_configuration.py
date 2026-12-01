from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from perdura.abi.plugin.permission import ServicePermissionObject
from perdura.abi.plugin.provider_search import (
    USER_CONFIGURABLE_WEB_SEARCH_PROVIDERS,
    WebSearchProvider,
)
from perdura.abi.plugin.security import SecretBindingMetadata
from pydantic import BaseModel, ConfigDict, field_validator

WEB_SEARCH_KEY_ENV: dict[str, str] = {
    "jina_api_key": "JINA_API_KEY",
    "tavily_api_key": "TAVILY_API_KEY",
    "brave_api_key": "BRAVE_API_KEY",
    "serpapi_api_key": "SERPAPI_API_KEY",
}


@dataclass(frozen=True)
class PreparedWebSearchService:
    """Host-selected metadata; current records and permissions still govern use."""

    provider: WebSearchProvider
    target: ServicePermissionObject
    credential: SecretBindingMetadata


class WebSearchSettingsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    providers: tuple[WebSearchProvider, ...] = ()
    configured_keys: tuple[str, ...] = ()
    ready_providers: tuple[WebSearchProvider, ...] = ()

    @field_validator("providers")
    @classmethod
    def _validate_selected_provider(
        cls,
        value: tuple[WebSearchProvider, ...],
    ) -> tuple[WebSearchProvider, ...]:
        return _require_selected_web_search_providers(value)

    @field_validator("ready_providers")
    @classmethod
    def _validate_user_configurable_providers(
        cls,
        value: tuple[WebSearchProvider, ...],
    ) -> tuple[WebSearchProvider, ...]:
        return _require_user_configurable_web_search_providers(value)


class WebSearchSettingsPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    providers: tuple[WebSearchProvider, ...] = ()

    @field_validator("providers")
    @classmethod
    def _validate_user_configurable_providers(
        cls,
        value: tuple[WebSearchProvider, ...],
    ) -> tuple[WebSearchProvider, ...]:
        return _require_selected_web_search_providers(value)


def _require_user_configurable_web_search_providers(
    providers: tuple[WebSearchProvider, ...],
) -> tuple[WebSearchProvider, ...]:
    invalid = [
        provider.value
        for provider in providers
        if provider not in USER_CONFIGURABLE_WEB_SEARCH_PROVIDERS
    ]
    if invalid:
        rendered = ", ".join(sorted(invalid))
        raise ValueError(
            f"tool-web.providers only accepts API-key providers; invalid=[{rendered}]"
        )
    return providers


def _require_selected_web_search_providers(
    providers: tuple[WebSearchProvider, ...],
) -> tuple[WebSearchProvider, ...]:
    providers = _require_user_configurable_web_search_providers(providers)
    if len(providers) > 1:
        rendered = ", ".join(provider.value for provider in providers)
        raise ValueError(
            "tool-web.providers accepts at most one API-key backend; "
            f"invalid=[{rendered}]"
        )
    return providers


def configured_web_search_keys(configured_names: frozenset[str]) -> tuple[str, ...]:
    return tuple(
        field_name
        for field_name, env_name in WEB_SEARCH_KEY_ENV.items()
        if env_name in configured_names
    )


_API_KEY_FIELD_BY_PROVIDER: dict[WebSearchProvider, str] = {
    WebSearchProvider.JINA: "jina_api_key",
    WebSearchProvider.TAVILY: "tavily_api_key",
    WebSearchProvider.BRAVE: "brave_api_key",
    WebSearchProvider.SERPAPI: "serpapi_api_key",
}


def web_search_api_key_env(provider: WebSearchProvider) -> str:
    return WEB_SEARCH_KEY_ENV[_API_KEY_FIELD_BY_PROVIDER[provider]]


def web_search_endpoint(provider: WebSearchProvider) -> str:
    """The declared endpoint of one fixed, API-key search provider."""
    match provider:
        case WebSearchProvider.TAVILY:
            return "https://api.tavily.com/search"
        case WebSearchProvider.BRAVE:
            return "https://api.search.brave.com/res/v1/web/search"
        case WebSearchProvider.SERPAPI:
            return "https://serpapi.com/search"
        case WebSearchProvider.JINA:
            return "https://s.jina.ai/"
        case _:
            raise ValueError(
                "The active model search route has no fixed provider endpoint"
            )


def web_search_ready_providers(
    configured_names: frozenset[str],
) -> tuple[WebSearchProvider, ...]:
    """API-key providers with a declared credential binding."""
    ready: list[WebSearchProvider] = [
        provider
        for provider, field_name in _API_KEY_FIELD_BY_PROVIDER.items()
        if WEB_SEARCH_KEY_ENV[field_name] in configured_names
    ]
    return tuple(ready)


def project_web_search_config_values(
    values: Mapping[str, object],
    secret_configured: Callable[[str], bool],
) -> WebSearchSettingsView:
    """Project stored values and scoped readiness without runtime acquisition."""
    configured_names = frozenset(
        name for name in WEB_SEARCH_KEY_ENV.values() if secret_configured(name)
    )
    return WebSearchSettingsView.model_validate(
        {
            **values,
            "configured_keys": configured_web_search_keys(configured_names),
            "ready_providers": web_search_ready_providers(configured_names),
        }
    )


__all__ = [
    "WEB_SEARCH_KEY_ENV",
    "PreparedWebSearchService",
    "WebSearchSettingsPatch",
    "WebSearchSettingsView",
    "configured_web_search_keys",
    "project_web_search_config_values",
    "web_search_api_key_env",
    "web_search_endpoint",
    "web_search_ready_providers",
]
