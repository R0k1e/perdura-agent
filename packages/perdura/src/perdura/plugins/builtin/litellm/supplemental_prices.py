"""Offline prices for models missing from LiteLLM's bundled table."""

from collections.abc import Mapping
from typing import NamedTuple


class _TokenPrice(NamedTuple):
    input_per_token: float
    output_per_token: float


# The bundled table wins. Remove rows once it carries them.
SUPPLEMENTAL_MODEL_PRICES: Mapping[str, _TokenPrice] = {
    # LiteLLM's upstream entry for the bare model name.
    "claude-fable-5-2": _TokenPrice(input_per_token=8e-06, output_per_token=4e-05),
    # OpenAI Standard API prices, published 2026-11-17:
    # https://openai.com/index/introducing-gpt-6-2-astra-sol/
    "gpt-6.2-sol": _TokenPrice(input_per_token=2e-06, output_per_token=1e-05),
}
