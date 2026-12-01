"""Stable package-resource locator for the compiled dashboard bundle."""

from pathlib import Path

_PACKAGE_ROOT = Path(__file__).resolve().parents[2]

DASHBOARD_ASSETS_DIR = _PACKAGE_ROOT / "assets" / "dashboard"

__all__ = ["DASHBOARD_ASSETS_DIR"]
