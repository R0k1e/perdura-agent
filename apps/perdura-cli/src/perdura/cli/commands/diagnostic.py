"""`perdura export diagnose` — the sole local redacted support exporter."""

from __future__ import annotations

from pathlib import Path

import typer
from perdura.cli.compositions import DIAGNOSE
from perdura.cli.context import CliDependencies

CONTEXT_ID_OPTION = typer.Option(
    None,
    "--context-id",
    help="Context id to diagnose.",
)
OUTPUT_OPTION = typer.Option(
    None,
    "--output",
    help="Diagnosis ZIP output path.",
)
INCLUDE_DESCENDANTS_OPTION = typer.Option(
    False,
    "--include-descendants",
    help=(
        "Diagnose this Context and every descendant recorded in the Instance directory."
    ),
)


def diagnose_command(
    context: typer.Context,
    context_id: str | None = CONTEXT_ID_OPTION,
    output: Path | None = OUTPUT_OPTION,
    include_descendants: bool = INCLUDE_DESCENDANTS_OPTION,
) -> int:
    """Write one versioned redacted diagnosis ZIP without network upload."""
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("diagnostic CLI dependencies are unavailable")
    return dependencies.compositions.resolve(DIAGNOSE)(
        context_id=context_id,
        output=output,
        include_descendants=include_descendants,
    )


__all__ = ["diagnose_command"]
