"""Fix third-party SDK import settings before the Host starts workers."""

from __future__ import annotations

import os
import threading
from importlib.metadata import distribution

from perdura.primitive.sdk_environment import (
    CUSTOM_TIKTOKEN_CACHE_DIR_ENV,
    TIKTOKEN_CACHE_DIR_ENV,
    configure_litellm_environment,
)

_initialization_lock = threading.Lock()
_initialized = False


def configure_host_sdk_environment() -> None:
    """Set process-wide SDK inputs once without importing the SDK."""
    global _initialized
    with _initialization_lock:
        if _initialized:
            return
        cache_directory = os.environ.get(CUSTOM_TIKTOKEN_CACHE_DIR_ENV) or str(
            distribution("litellm").locate_file("litellm/litellm_core_utils/tokenizers")
        )
        configured: dict[str, str] = {}
        configure_litellm_environment(configured)
        configured[CUSTOM_TIKTOKEN_CACHE_DIR_ENV] = cache_directory
        configured[TIKTOKEN_CACHE_DIR_ENV] = cache_directory
        os.environ.update(configured)
        _initialized = True


__all__ = [
    "configure_host_sdk_environment",
]
