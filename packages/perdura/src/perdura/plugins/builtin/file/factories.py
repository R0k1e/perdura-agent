"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.file.driver import FileDriver


def build_file_driver(ctx: PluginRuntimeContext) -> FileDriver:
    return FileDriver(implementations=ctx.implementations)
