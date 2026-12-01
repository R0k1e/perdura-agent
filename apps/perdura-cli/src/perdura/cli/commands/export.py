"""Offline artifact exports."""

from __future__ import annotations

import typer
from perdura.cli.commands.diagnostic import diagnose_command
from perdura.cli.commands.trajectory import trajectory_command

export_app = typer.Typer(
    add_completion=False,
)
export_app.command("trajectory")(trajectory_command)
export_app.command("diagnose")(diagnose_command)

__all__ = ["export_app"]
