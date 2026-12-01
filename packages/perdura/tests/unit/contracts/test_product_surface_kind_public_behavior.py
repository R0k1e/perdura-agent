from __future__ import annotations

import pytest
from perdura.contracts.update_surface import ProductSurfaceKind


def test_product_surface_kind_has_independent_client_host_values() -> None:
    assert tuple(surface.value for surface in ProductSurfaceKind) == (
        "web-browser",
        "desktop-app",
        "mobile-app",
        "demo-standalone",
        "cli",
    )


@pytest.mark.parametrize(
    "legacy_value",
    ("browser-local", "desktop-embedded", "mobile-remote"),
)
def test_legacy_runtime_values_are_rejected(legacy_value: str) -> None:
    with pytest.raises(ValueError):
        ProductSurfaceKind(legacy_value)
