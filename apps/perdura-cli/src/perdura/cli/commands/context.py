"""CLI Context list through a running Host."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from perdura.cli.commands.workspace import run_remote_operation
from perdura.cli.connection_options import API_TOKEN_FILE_OPTION, CONNECT_OPTION
from perdura.sdk import Client, PublicContextListView, RemoteFailure
from returns.result import Result

context_app = typer.Typer(
    add_completion=False,
)


@context_app.callback()
def context_group() -> None:
    """Read Contexts on a running Host."""


@context_app.command("list")
def list_command(
    context: typer.Context,
    connect: Annotated[str, CONNECT_OPTION],
    api_token_file: Annotated[Path | None, API_TOKEN_FILE_OPTION] = None,
) -> int:
    """List every Context with its layer: personal, workspace or child (worker)."""

    async def operation(
        client: Client,
    ) -> Result[PublicContextListView, RemoteFailure]:
        return await client.contexts.list()

    return run_remote_operation(context, connect, api_token_file, operation)


__all__ = ["context_app"]
