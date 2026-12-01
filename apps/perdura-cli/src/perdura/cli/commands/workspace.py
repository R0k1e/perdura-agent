"""CLI workspace list, show, archive, restore and delete through a running Host."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import anyio
import typer
from perdura.cli.connection_options import API_TOKEN_FILE_OPTION, CONNECT_OPTION
from perdura.cli.context import CliDependencies
from perdura.cli.protocol_stdout import protocol_stdout, reserve_protocol_stdout
from perdura.sdk import (
    Client,
    ContextId,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
    PublicWorkspaceDeletionView,
    PublicWorkspaceLifecycleView,
    PublicWorkspaceListView,
    PublicWorkspaceRestoreRequest,
    RemoteFailure,
)
from pydantic import BaseModel
from returns.result import Failure, Result

workspace_app = typer.Typer(
    add_completion=False,
)

WORKSPACE_ID_ARGUMENT = typer.Argument(help="Workspace identity.")
EXPECTED_REVISION_OPTION = typer.Option(
    "--expected-revision",
    help="Expected workspace revision.",
)
WAIT_FOR_ARCHIVED_OPTION = typer.Option(
    "--wait-for-archived",
    help="Wait until the workspace is archived.",
)


def _dependencies(context: typer.Context) -> CliDependencies:
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("workspace CLI dependencies are unavailable")
    return dependencies


async def _invoke[Outcome: BaseModel](
    dependencies: CliDependencies,
    connect: str,
    api_token_file: Path | None,
    operation: Callable[[Client], Awaitable[Result[Outcome, RemoteFailure]]],
) -> int:
    with reserve_protocol_stdout():
        if dependencies.instance_explicit:
            raise typer.BadParameter("--instance cannot be combined with --connect")
        if api_token_file is not None and not connect:
            raise typer.BadParameter("--api-token-file requires --connect")
        try:
            connection = dependencies.remote_client_factory.connect(
                connect,
                token_file=api_token_file,
                instance_root=dependencies.store_root,
            )
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(
                "The Instance API token file is missing or invalid; "
                "provide --api-token-file."
            ) from exc
        async with connection as client:
            result = await operation(client)
        if isinstance(result, Failure):
            typer.echo(result.failure().model_dump_json(), err=True)
            return 2
        typer.echo(result.unwrap().model_dump_json(), file=protocol_stdout())
        return 0


def run_remote_operation[Outcome: BaseModel](
    context: typer.Context,
    connect: str,
    api_token_file: Path | None,
    operation: Callable[[Client], Awaitable[Result[Outcome, RemoteFailure]]],
) -> int:
    return anyio.run(
        _invoke,
        _dependencies(context),
        connect,
        api_token_file,
        operation,
    )


@workspace_app.command("list")
def list_command(
    context: typer.Context,
    connect: Annotated[str, CONNECT_OPTION],
    api_token_file: Annotated[Path | None, API_TOKEN_FILE_OPTION] = None,
) -> int:
    """List workspaces on the connected Host."""

    async def operation(
        client: Client,
    ) -> Result[PublicWorkspaceListView, RemoteFailure]:
        return await client.workspaces.list()

    return run_remote_operation(context, connect, api_token_file, operation)


@workspace_app.command("show")
def show_command(
    context: typer.Context,
    workspace_id: Annotated[str, WORKSPACE_ID_ARGUMENT],
    connect: Annotated[str, CONNECT_OPTION],
    api_token_file: Annotated[Path | None, API_TOKEN_FILE_OPTION] = None,
    wait_for_archived: Annotated[bool, WAIT_FOR_ARCHIVED_OPTION] = False,
) -> int:
    """Print one workspace's lifecycle."""

    async def operation(
        client: Client,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await client.workspaces.lifecycle(
            ContextId(workspace_id), wait_for_archived=wait_for_archived
        )

    return run_remote_operation(context, connect, api_token_file, operation)


@workspace_app.command("archive")
def archive_command(
    context: typer.Context,
    workspace_id: Annotated[str, WORKSPACE_ID_ARGUMENT],
    expected_revision: Annotated[int, EXPECTED_REVISION_OPTION],
    connect: Annotated[str, CONNECT_OPTION],
    api_token_file: Annotated[Path | None, API_TOKEN_FILE_OPTION] = None,
    wait_for_archived: Annotated[bool, WAIT_FOR_ARCHIVED_OPTION] = False,
) -> int:
    """Archive a workspace."""

    async def operation(
        client: Client,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await client.workspaces.archive(
            ContextId(workspace_id),
            PublicWorkspaceArchiveRequest(expected_revision=expected_revision),
            wait_for_archived=wait_for_archived,
            idempotency_key=IdempotencyKey(uuid4().hex),
        )

    return run_remote_operation(context, connect, api_token_file, operation)


@workspace_app.command("restore")
def restore_command(
    context: typer.Context,
    workspace_id: Annotated[str, WORKSPACE_ID_ARGUMENT],
    expected_revision: Annotated[int, EXPECTED_REVISION_OPTION],
    connect: Annotated[str, CONNECT_OPTION],
    api_token_file: Annotated[Path | None, API_TOKEN_FILE_OPTION] = None,
) -> int:
    """Restore an archived workspace."""

    async def operation(
        client: Client,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await client.workspaces.restore(
            ContextId(workspace_id),
            PublicWorkspaceRestoreRequest(expected_revision=expected_revision),
            idempotency_key=IdempotencyKey(uuid4().hex),
        )

    return run_remote_operation(context, connect, api_token_file, operation)


@workspace_app.command("delete")
def delete_command(
    context: typer.Context,
    workspace_id: Annotated[str, WORKSPACE_ID_ARGUMENT],
    connect: Annotated[str, CONNECT_OPTION],
    api_token_file: Annotated[Path | None, API_TOKEN_FILE_OPTION] = None,
) -> int:
    """Delete a closed workspace and its subtree."""

    async def operation(
        client: Client,
    ) -> Result[PublicWorkspaceDeletionView, RemoteFailure]:
        return await client.workspaces.delete(
            ContextId(workspace_id),
            PublicWorkspaceDeleteRequest(),
            idempotency_key=IdempotencyKey(uuid4().hex),
        )

    return run_remote_operation(context, connect, api_token_file, operation)


__all__ = ["run_remote_operation", "workspace_app"]
