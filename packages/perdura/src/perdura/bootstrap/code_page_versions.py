"""Ask a page a Context's sources rest on for its version, through the Web plugin."""

from importlib import import_module
from types import ModuleType

from perdura.abi.execution.source_version import SourceRead, SourceVersion
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.source_reconciliation import (
    PAGE_CHECK_SECONDS,
    ReadPage,
    SourceUnavailable,
)


def page_reader(network: TaskEgressAuthority) -> ReadPage:
    """Ask a page for its version under the Context's permissions.

    It never asks a person: a page the Context may not read now cannot be
    checked.
    """

    async def read(source: SourceRead) -> SourceVersion | None:
        # The Web plugin owns HTTP, and is first needed by a page that was read.
        pages: ModuleType = import_module("perdura.plugins.builtin.web.source_version")
        try:
            return await pages.current_page_version(
                source, network, timeout_seconds=PAGE_CHECK_SECONDS
            )
        except pages.PageVersionUnavailable as error:
            raise SourceUnavailable(str(error)) from error
        except PermissionError as error:
            raise SourceUnavailable("this Agent may not read the page now") from error

    return read


__all__ = ["page_reader"]
