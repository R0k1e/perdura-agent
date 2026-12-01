"""`perdura export trajectory` — export one Context's canonical evidence."""

from __future__ import annotations

from pathlib import Path

import typer
from perdura.cli.compositions import TRAJECTORY_EXPORT
from perdura.cli.context import CliDependencies

CONTEXT_ID_OPTION = typer.Option(
    ..., "--context-id", help="Context whose trajectory to export."
)
OUTPUT_OPTION = typer.Option(
    None,
    "--output",
    help="Trajectory ZIP output path; defaults to perdura-trajectory.zip.",
)


def trajectory_command(
    context: typer.Context,
    context_id: str = CONTEXT_ID_OPTION,
    output: Path | None = OUTPUT_OPTION,
) -> int:
    """Write one non-overwriting Perdura-native Context trajectory ZIP."""
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("trajectory CLI dependencies are unavailable")
    return dependencies.compositions.resolve(TRAJECTORY_EXPORT)(
        context_id=context_id,
        output=output,
    )


__all__ = ["trajectory_command"]
