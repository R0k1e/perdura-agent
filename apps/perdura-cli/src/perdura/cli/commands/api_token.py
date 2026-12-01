"""Owner-only Instance API credential operations."""

from __future__ import annotations

import json

import typer
from perdura.cli.compositions import API_TOKEN_PATH, API_TOKEN_ROTATE
from perdura.cli.context import (
    ApiTokenOperation,
    CliCompositionReference,
    CliDependencies,
)

api_token_app = typer.Typer(
    add_completion=False, context_settings={"help_option_names": ["-h", "--help"]}
)


def _operate(
    context: typer.Context, reference: CliCompositionReference[ApiTokenOperation]
) -> None:
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("api-token CLI dependencies are unavailable")
    try:
        path = dependencies.compositions.resolve(reference)(
            instance_root=dependencies.store_root
        )
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(
            "The Instance API credential operation failed. Rotation requires a running Host."
        ) from exc
    typer.echo(json.dumps({"path": str(path)}))


@api_token_app.command("path")
def api_token_path(context: typer.Context) -> None:
    """Ensure the Instance credential exists and print only its file path."""
    _operate(context, API_TOKEN_PATH)


@api_token_app.command("rotate")
def api_token_rotate(context: typer.Context) -> None:
    """Ask the running Host to rotate its credential and print its file path."""
    _operate(context, API_TOKEN_ROTATE)
