"""Pure SDK import settings shared by Host and sandbox composition."""

from collections.abc import MutableMapping

LOCAL_MODEL_COST_MAP_ENV = "LITELLM_LOCAL_MODEL_COST_MAP"
LITELLM_MODE_ENV = "LITELLM_MODE"
LITELLM_CONSOLE_LEVEL_ENV = "LITELLM_LOG"
TIKTOKEN_CACHE_DIR_ENV = "TIKTOKEN_CACHE_DIR"
CUSTOM_TIKTOKEN_CACHE_DIR_ENV = "CUSTOM_TIKTOKEN_CACHE_DIR"
LOCAL_MODEL_COST_MAP_VALUE = "true"
LITELLM_MODE_PRODUCTION = "PRODUCTION"
LITELLM_CONSOLE_LEVEL_CRITICAL = "CRITICAL"


def configure_litellm_environment(environment: MutableMapping[str, str]) -> None:
    """Keep SDK startup offline and independent of ancestor dotenv files.

    Production mode stops LiteLLM's import-time dotenv walk from reaching
    outside a sandbox's workdir. The SDK's own console handler, which writes
    to the terminal during its import before the Host can remove it, admits
    only critical records. Only the supplied mapping is changed.
    """
    environment[LOCAL_MODEL_COST_MAP_ENV] = LOCAL_MODEL_COST_MAP_VALUE
    environment[LITELLM_MODE_ENV] = LITELLM_MODE_PRODUCTION
    environment[LITELLM_CONSOLE_LEVEL_ENV] = LITELLM_CONSOLE_LEVEL_CRITICAL


__all__ = [
    "CUSTOM_TIKTOKEN_CACHE_DIR_ENV",
    "LITELLM_CONSOLE_LEVEL_CRITICAL",
    "LITELLM_CONSOLE_LEVEL_ENV",
    "LITELLM_MODE_ENV",
    "LITELLM_MODE_PRODUCTION",
    "LOCAL_MODEL_COST_MAP_ENV",
    "LOCAL_MODEL_COST_MAP_VALUE",
    "TIKTOKEN_CACHE_DIR_ENV",
    "configure_litellm_environment",
]
