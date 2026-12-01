"""Typer surface for the structured NDJSON session adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import anyio
import typer
from perdura.cli.connection_options import API_TOKEN_FILE_OPTION, CONNECT_OPTION
from perdura.cli.context import CliDependencies
from perdura.cli.session_adapter import run_session_command


def session_command(
    context: typer.Context,
    connect: Annotated[str | None, CONNECT_OPTION] = None,
    api_token_file: Annotated[Path | None, API_TOKEN_FILE_OPTION] = None,
) -> int:
    """Exchange UTF-8 NDJSON protocol objects over stdin and stdout."""
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError(
            "session_command: CLI dependencies are unavailable; "
            f"dependency_type={type(dependencies).__qualname__!r}"
        )

    async def execute() -> int:
        return await run_session_command(
            connect,
            application_factory=dependencies.application_factory,
            store_root=dependencies.store_root,
            instance_explicit=dependencies.instance_explicit,
            backend_server_state=dependencies.backend_server_state,
            remote_client_factory=dependencies.remote_client_factory,
            api_token_file=api_token_file,
        )

    return anyio.run(execute)


__all__ = ("session_command",)
