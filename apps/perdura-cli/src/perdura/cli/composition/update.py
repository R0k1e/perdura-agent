"""Product-update infrastructure adapter for the CLI surface."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.bootstrap.http_server import installed_dashboard_issue
from perdura.contracts.update_surface import ProductSurfaceKind
from perdura.infra.update_surface import build_product_update_summary

if TYPE_CHECKING:
    from perdura.app.update_models import ProductUpdateSummary


def build_cli_product_update_summary(
    *, current_backend_version: str
) -> ProductUpdateSummary:
    return build_product_update_summary(
        ProductSurfaceKind.CLI,
        current_backend_version=current_backend_version,
    )


__all__ = ["build_cli_product_update_summary", "installed_dashboard_issue"]
