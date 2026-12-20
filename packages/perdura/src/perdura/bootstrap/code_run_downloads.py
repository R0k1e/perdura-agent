"""The downloads a Context's code started, held apart from its Python process."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.app.config.final_bootstrap import FinalBootstrapConfig
from perdura.infra.runtime.registration import build_vfs_dispatcher
from perdura.kernel.vfs.port import IVFSDispatcher
from perdura.primitive.identities import ContextId, OperationId

if TYPE_CHECKING:
    from perdura.plugins.builtin.web.driver import WebDownloadDriver


class CodeRunDownloads:
    """One Host's downloads for CodeRuns; each ends with its Context, not its code.

    A process closes when it is idle or its permissions narrow, and a CodeRun
    can fail, while a download it started still runs. The driver therefore
    belongs to the Host, and a Context's execution releases its own downloads.
    """

    def __init__(self, bootstrap: FinalBootstrapConfig) -> None:
        self._driver: WebDownloadDriver | None = None
        self._bootstrap = bootstrap
        self._dispatchers: dict[ContextId, IVFSDispatcher] = {}

    async def open_context(self, context_id: ContextId) -> IVFSDispatcher:
        driver = self._driver
        if driver is None:
            # The driver is first needed when opening an executable residency.
            driver_type: type[WebDownloadDriver] = import_module(
                "perdura.plugins.builtin.web.driver"
            ).WebDownloadDriver
            driver = self._driver = driver_type()
        await driver.open_context(context_id)
        dispatcher = self._dispatchers.get(context_id)
        if dispatcher is None:
            # A call finds its driver under its own Context, never the Instance.
            dispatcher = build_vfs_dispatcher(self._bootstrap)
            dispatcher.register_kernel_ops(
                driver.ops(), owner=(OwnerScopeKind.CONTEXT, context_id)
            )
            self._dispatchers[context_id] = dispatcher
        return dispatcher

    def owns(self, context_id: ContextId, operation_id: OperationId) -> bool:
        return self._driver is not None and self._driver.owns_operation(
            operation_id, context_id=context_id
        )

    async def release_context(self, context_id: ContextId) -> None:
        self._dispatchers.pop(context_id, None)
        if self._driver is not None:
            await self._driver.release_context(context_id)


__all__ = ["CodeRunDownloads"]
