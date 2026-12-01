"""Naming rule for the per-model API key secret.

Model settings themselves are Messages in the instance MessageLog; this module
holds only the deterministic secret name derived from a model ID, which the
settings use cases need when they bind a key.
"""

from __future__ import annotations

import re


def model_api_key_env_name(model_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9]+", "_", model_id.strip()).strip("_").upper()
    if not safe_id:
        raise ValueError("Settings model API key env name requires a model ID")
    return f"PERDURA_MODEL_{safe_id}_API_KEY"
