"""`perdura uninstall` -- remove what installing Perdura left behind."""

from __future__ import annotations

import typer
from perdura.cli.compositions import UNINSTALL
from perdura.cli.context import CliDependencies

KEEP_DATA_OPTION = typer.Option(
    False,
    "--keep-data",
    help="Keep the Instance directory, its lock and its keyring secrets.",
)
YES_OPTION = typer.Option(
    False,
    "--yes",
    help="Remove the listed footprints without an interactive confirmation.",
)


def uninstall_command(
    context: typer.Context,
    keep_data: bool = KEEP_DATA_OPTION,
    yes: bool = YES_OPTION,
) -> int:
    """List Perdura's footprints, confirm, then remove them."""
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("uninstall CLI dependencies are unavailable")
    return dependencies.compositions.resolve(UNINSTALL)(
        instance_root=dependencies.store_root,
        keep_data=keep_data,
        yes=yes,
    )


__all__ = ["uninstall_command"]
