"""The price a model has in litellm's bundled table, offline and per 1M tokens."""

from __future__ import annotations

import pytest
from perdura.abi.plugin.provider import (
    ProviderCapability,
    ProviderCredentialMode,
    ProviderModelMetadata,
    WireProtocol,
)
from perdura.infra.runtime.config.model_price import read_model_price
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.plugins.builtin.litellm.service import (
    SUPPLEMENTAL_MODEL_PRICES,
    litellm_model_price,
)

litellm = _litellm_bind("litellm")


def _model(provider: str, name: str) -> ProviderModelMetadata:
    return ProviderModelMetadata(model_name=name, provider=provider)


def test_a_model_in_the_table_reports_its_price_per_million_tokens() -> None:
    entry = litellm.model_cost["gpt-4o"]

    price = litellm_model_price(_model("openai", "gpt-4o"))

    assert price is not None
    assert price.input_per_1m == pytest.approx(entry["input_cost_per_token"] * 1e6)
    assert price.output_per_1m == pytest.approx(entry["output_cost_per_token"] * 1e6)


def test_the_responses_provider_resolves_like_the_openai_provider() -> None:
    assert litellm_model_price(_model("responses", "gpt-4o")) == litellm_model_price(
        _model("openai", "gpt-4o")
    )


def test_a_model_the_table_lacks_has_no_price() -> None:
    assert litellm_model_price(_model("openai", "no-such-model-9000")) is None


def _resolver():
    api = ProviderCapability(
        provider_name="openai",
        model_price_resolver=litellm_model_price,
        wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
    )
    subscription = ProviderCapability(
        provider_name="codex",
        credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
        equivalent_api_provider="openai",
        wire_protocol=WireProtocol.OPENAI_RESPONSES,
    )
    capabilities = {"openai": api, "codex": subscription}
    return capabilities.get


def test_a_subscription_model_is_priced_at_its_equivalent_api_model() -> None:
    resolve = _resolver()

    subscription = read_model_price("codex", "gpt-4o", resolve_capability=resolve)
    api = read_model_price("openai", "gpt-4o", resolve_capability=resolve)

    assert subscription is not None
    assert subscription == api


def test_an_unregistered_provider_or_blank_model_has_no_price() -> None:
    resolve = _resolver()

    assert read_model_price("nobody", "gpt-4o", resolve_capability=resolve) is None
    assert read_model_price("openai", "  ", resolve_capability=resolve) is None


@pytest.mark.parametrize(
    "name",
    ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"],
)
def test_a_current_model_has_a_price_in_the_bundled_table(name: str) -> None:
    price = litellm_model_price(_model("anthropic", name))

    assert price is not None
    assert price.input_per_1m > 0
    assert price.output_per_1m > 0


@pytest.mark.parametrize(
    ("provider", "name"),
    [
        ("anthropic", "claude-opus-9-9"),
        ("openai", "gpt-9-no-such-model"),
    ],
)
def test_a_name_the_table_does_not_describe_has_no_price_not_a_zero_price(
    provider: str, name: str
) -> None:
    assert litellm_model_price(_model(provider, name)) is None


def test_a_supplemented_name_is_still_absent_from_the_bundled_table() -> None:
    described = [
        name for name in SUPPLEMENTAL_MODEL_PRICES if name in litellm.model_cost
    ]

    assert described == [], (
        "the bundled table now describes these names; delete their entries "
        f"from SUPPLEMENTAL_MODEL_PRICES: {described}"
    )
