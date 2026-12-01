"""Read-model: list selectable models for a provider via its capability lister.

Mirrors ``account_usage.fetch_account_usage_result``: resolve the provider
capability, and if it exposes a ``model_lister`` delegate to it; otherwise return
an unavailable result. The lister itself owns live querying; no lister may pad a
failed query with a built-in model list.
"""

from __future__ import annotations

from anyio import to_thread
from perdura.abi.plugin.provider import (
    ModelListSource,
    ProviderCapabilityResolver,
    ProviderModelListRequest,
    ProviderModelListResult,
)


async def list_provider_models(
    provider: str | None,
    *,
    resolve_capability: ProviderCapabilityResolver,
    auth_file: str | None = None,
) -> ProviderModelListResult:
    normalized_provider = provider.strip().lower() if isinstance(provider, str) else ""
    if normalized_provider in {"", "auto"}:
        return ProviderModelListResult(source=ModelListSource.UNAVAILABLE)
    capability = resolve_capability(normalized_provider)
    if capability is None or capability.model_lister is None:
        return ProviderModelListResult(source=ModelListSource.UNAVAILABLE)
    request = ProviderModelListRequest(
        provider=normalized_provider, auth_file=auth_file
    )
    return await to_thread.run_sync(
        capability.model_lister,
        request,
        abandon_on_cancel=False,
    )


__all__ = ["list_provider_models"]
