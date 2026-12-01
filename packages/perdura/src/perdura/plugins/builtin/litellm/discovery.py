from __future__ import annotations

# Single user-facing provider name that selects the OpenAI Responses API.
# It routes through litellm's `openai` provider; the Responses choice is encoded
# by this name alone (there is no separate use_responses_api flag).
RESPONSES_PROVIDER = "responses"


def resolve_litellm_provider_runtime(provider: str) -> tuple[str, bool]:
    """Single runtime authority: configured provider name →
    (litellm provider prefix, whether to use the Responses API).
    """
    normalized = provider.strip().casefold()
    if normalized == RESPONSES_PROVIDER:
        return "openai", True
    return provider.strip(), False


__all__ = [
    "RESPONSES_PROVIDER",
    "resolve_litellm_provider_runtime",
]
