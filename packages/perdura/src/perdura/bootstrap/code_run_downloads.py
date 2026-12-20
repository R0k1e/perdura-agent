"""The downloads a Context's code started, held apart from its Python process."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from perdura.primitive.identities import ContextId, OperationId

if TYPE_CHECKING:
    from perdura.plugins.builtin.web.driver import WebDownloadDriver


class CodeRunDownloads:
    """One Host's downloads for CodeRuns; each ends with its Context, not its code.

    A process closes when it is idle or its permissions narrow, and a CodeRun
    can fail, while a download it started still runs. The driver therefore
    belongs to the Host, and a Context's execution releases its own downloads.
    """

    def __init__(self) -> None:
        self._driver: WebDownloadDriver | None = None

    async def open_context(self, context_id: ContextId) -> WebDownloadDriver:
        driver = self._driver
        if driver is None:
            # The driver is first needed when opening an executable residency.
            driver_type: type[WebDownloadDriver] = import_module(
                "perdura.plugins.builtin.web.driver"
            ).WebDownloadDriver
            driver = self._driver = driver_type()
        await driver.open_context(context_id)
        return driver

    def owns(self, context_id: ContextId, operation_id: OperationId) -> bool:
        return self._driver is not None and self._driver.owns_operation(
            operation_id, context_id=context_id
        )

    async def release_context(self, context_id: ContextId) -> None:
        if self._driver is not None:
            await self._driver.release_context(context_id)


__all__ = ["CodeRunDownloads"]
