"""Shared remote operator connection options."""

import typer

CONNECT_OPTION = typer.Option(
    "--connect", help="Address of a running `perdura start` application host."
)
API_TOKEN_FILE_OPTION = typer.Option(
    "--api-token-file",
    exists=True,
    file_okay=True,
    dir_okay=False,
    help="Read the remote Instance API token from this owner-only file.",
)
