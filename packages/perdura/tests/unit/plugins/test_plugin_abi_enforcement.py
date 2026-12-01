"""Loader enforces the plugin ABI range against abi.__abi__."""

from __future__ import annotations

import pytest
from perdura.abi import __abi__ as ABI_VERSION
from perdura.abi.plugin.manifest import PluginManifest
from perdura.infra.plugin.abi_validation import (
    PluginAbiError,
    enforce_abi_compatibility,
)


def _manifest(abi: int) -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "probe",
            "version": "1.0.0",
            "description": "probe",
            "extensions": {
                "dev.perdura": {
                    "abi": abi,
                    "entrypoint": "dev.perdura/plugin.py:register",
                }
            },
        }
    )


def test_current_abi_is_admitted() -> None:
    enforce_abi_compatibility(_manifest(ABI_VERSION), origin="test")


def test_default_manifest_abi_is_one() -> None:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "probe",
            "version": "1.0.0",
            "description": "probe",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )
    assert manifest.abi == 1


def test_future_abi_is_refused() -> None:
    with pytest.raises(PluginAbiError) as excinfo:
        enforce_abi_compatibility(_manifest(ABI_VERSION + 1), origin="future.plugin")
    message = str(excinfo.value)
    assert "enforce_abi_compatibility" in message  # location
    assert f"abi.__abi__={ABI_VERSION}" in message  # context
    assert "future.plugin" in message  # origin


def test_zero_abi_is_rejected_at_manifest_validation() -> None:
    with pytest.raises(ValueError, match="abi must be a positive ABI number"):
        _manifest(0)
