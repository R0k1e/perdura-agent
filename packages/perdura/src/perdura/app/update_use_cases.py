from __future__ import annotations

from typing import Protocol

from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    boundary_result,
)
from perdura.app.update_models import ProductUpdateSummary
from perdura.contracts.update_surface import ProductSurfaceKind
from returns.result import Result


class UpdateSummaryProvider(Protocol):
    async def __call__(
        self,
        surface_kind: ProductSurfaceKind,
        *,
        current_backend_version: str | None,
    ) -> ProductUpdateSummary: ...


class ProductVersionProvider(Protocol):
    def __call__(self) -> str: ...


class UpdateApplicationService(Protocol):
    async def summary(
        self,
        context: BoundaryCallContext,
        surface_kind: ProductSurfaceKind,
    ) -> Result[ProductUpdateSummary, BoundaryError]: ...


class UpdateUseCases:
    def __init__(
        self,
        summary_provider: UpdateSummaryProvider,
        version_provider: ProductVersionProvider,
    ) -> None:
        self._summary_provider = summary_provider
        self._version_provider = version_provider

    async def summary(
        self,
        context: BoundaryCallContext,
        surface_kind: ProductSurfaceKind,
    ) -> Result[ProductUpdateSummary, BoundaryError]:
        del context

        async def operation() -> ProductUpdateSummary:
            return await self._summary_provider(
                surface_kind,
                current_backend_version=self._version_provider(),
            )

        return await boundary_result(operation)


__all__ = (
    "ProductVersionProvider",
    "UpdateApplicationService",
    "UpdateSummaryProvider",
    "UpdateUseCases",
)
