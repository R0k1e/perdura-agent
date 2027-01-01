"""`perdura api-token`: owner-only Instance API credential operations."""

import json
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import anyio
import typer
from perdura.cli.context import cli_dependencies
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.instance_lock import (
    instance_lock_path,
    read_instance_lock_holder,
)
from perdura.sdk import Client, IdempotencyKey
from returns.result import Failure

api_token_app = typer.Typer(
    add_completion=False, context_settings={"help_option_names": ["-h", "--help"]}
)


def ensure_api_token_path(instance_root: Path) -> Path:
    authority = InstanceApiToken(instance_root)
    authority.ensure()
    return authority.path


def rotate_api_token(instance_root: Path) -> Path:
    authority = InstanceApiToken(instance_root)
    holder = read_instance_lock_holder(instance_lock_path(instance_root))
    if holder is None or holder.listen_origin is None:
        raise ValueError("Start the Instance Host before rotating its credential.")
    anyio.run(_rotate_on_host, holder.listen_origin, authority.read())
    return authority.path


async def _rotate_on_host(origin: str, token: str) -> None:
    async with Client.connect(origin, token=token, timeout=30) as client:
        result = await client.rotate_api_token(
            idempotency_key=IdempotencyKey(uuid4().hex)
        )
    if isinstance(result, Failure):
        raise ValueError("The running Host could not rotate its credential.")


def _print_path(context: typer.Context, operation: Callable[[Path], Path]) -> None:
    try:
        path = operation(cli_dependencies(context).store_root)
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(
            "The Instance API credential operation failed. Rotation requires a running Host."
        ) from exc
    typer.echo(json.dumps({"path": str(path)}))


@api_token_app.command("path")
def api_token_path(context: typer.Context) -> None:
    """Ensure the Instance credential exists and print its file path as JSON."""
    _print_path(context, ensure_api_token_path)


@api_token_app.command("rotate")
def api_token_rotate(context: typer.Context) -> None:
    """Ask the running Host to rotate its credential and print its file path as JSON."""
    _print_path(context, rotate_api_token)
