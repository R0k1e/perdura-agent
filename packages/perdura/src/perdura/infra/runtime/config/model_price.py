"""Read-model: the price a bundled price table holds for one model name.

A provider that carries a price table declares a ``model_price_resolver``. A
subscription provider names the API provider whose table describes its models,
so a subscription model is priced at its equivalent API model.
"""

from __future__ import annotations

from anyio import to_thread
from perdura.abi.plugin.provider import (
    ProviderCapabilityResolver,
    ProviderCredentialMode,
    ProviderModelMetadata,
    ProviderModelPrice,
)
from perdura.app.config.derive import project_configured_model_prices
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.instance.settings_models import InstanceSettingsState


def read_configured_model_prices(
    settings: InstanceSettingsState, resolve_capability: ProviderCapabilityResolver
) -> ModelPrices:
    """Resolve listed prices for models whose settings carry no price."""
    models = project_configured_model_prices(settings)
    subscriptions: set[str] = set()
    for model_id, model in models.items():
        capability = resolve_capability(model.provider)
        if (
            capability is not None
            and capability.credential_mode is ProviderCredentialMode.LOCAL_SUBSCRIPTION
        ):
            subscriptions.add(model_id)
        models[model_id] = with_listed_price(model, resolve_capability)
    return ModelPrices(models, frozenset(subscriptions))


def with_listed_price(
    model: ProviderModelMetadata, resolve_capability: ProviderCapabilityResolver
) -> ProviderModelMetadata:
    """The model with the listed price when its settings carry none."""
    if model.input_price_per_1m > 0 or model.output_price_per_1m > 0:
        return model
    price = read_model_price(
        model.provider, model.model_name, resolve_capability=resolve_capability
    )
    if price is None:
        return model
    return model.model_copy(
        update={
            "input_price_per_1m": price.input_per_1m,
            "output_price_per_1m": price.output_per_1m,
        }
    )


def read_model_price(
    provider: str | None,
    model_name: str,
    *,
    resolve_capability: ProviderCapabilityResolver,
) -> ProviderModelPrice | None:
    normalized_provider = provider.strip().lower() if isinstance(provider, str) else ""
    name = model_name.strip()
    if not normalized_provider or not name:
        return None
    capability = resolve_capability(normalized_provider)
    if capability is None:
        return None
    target = capability.equivalent_api_provider or normalized_provider
    if target != normalized_provider:
        capability = resolve_capability(target)
        if capability is None:
            return None
    return capability.model_price_for(
        ProviderModelMetadata(model_name=name, provider=target)
    )


async def read_model_price_off_loop(
    provider: str | None,
    model_name: str,
    *,
    resolve_capability: ProviderCapabilityResolver,
) -> ProviderModelPrice | None:
    """Run the lookup in a worker: the first read imports the price table."""
    return await to_thread.run_sync(
        lambda: read_model_price(
            provider, model_name, resolve_capability=resolve_capability
        )
    )


__all__ = [
    "read_configured_model_prices",
    "read_model_price",
    "read_model_price_off_loop",
    "with_listed_price",
]
