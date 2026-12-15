"""Stable package-resource locator for the compiled dashboard bundle."""

from pathlib import Path

_PACKAGE_ROOT = Path(__file__).resolve().parents[2]

DASHBOARD_ASSETS_DIR = _PACKAGE_ROOT / "assets" / "dashboard"


def dashboard_bundle_issue(assets_dir: Path, expected_contract: str) -> str | None:
    """Give the reason this installed bundle cannot serve its Dashboard shell."""
    if not (assets_dir / "index.html").is_file():
        return "Dashboard index.html is missing."
    try:
        built_contract = (assets_dir / "contract-identity").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return "Dashboard contract identity is missing or unreadable."
    if built_contract.strip() != expected_contract:
        return "Dashboard contract does not match this installed Host."
    return None


__all__ = ["DASHBOARD_ASSETS_DIR", "dashboard_bundle_issue"]
