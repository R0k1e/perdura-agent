"""`observe wakes` and `observe maintenance`, read from the recorded stores."""

import json
from collections.abc import Callable
from typing import Annotated

import anyio
import typer
from perdura.cli.compositions import READ_RUNTIME_REPORT
from perdura.cli.context import CliDependencies
from perdura.cli.protocol_stdout import protocol_stdout
from perdura.primitive.identities import ContextId

CONTEXT_ID_OPTION = typer.Option(None, "--context-id", help="Only this Context.")


def register_runtime_reports(
    app: typer.Typer,
    *,
    dependencies: Callable[[typer.Context], CliDependencies],
    start_time: Callable[[str | None], float | None],
    since_option: object,
) -> None:
    def run(
        context: typer.Context,
        report: str,
        context_id: str | None,
        since: str | None,
        limit: int,
    ) -> int:
        selected = dependencies(context)
        read = selected.compositions.resolve(READ_RUNTIME_REPORT)
        started = start_time(since)

        async def answer():
            return await read(
                selected.store_root,
                report,
                context_id=None if context_id is None else ContextId(context_id),
                since=started,
                limit=limit,
            )

        try:
            answered = anyio.run(answer)
        except ValueError as error:
            typer.echo(
                json.dumps({"error": "report_unavailable", "message": str(error)}),
                err=True,
            )
            return 2
        typer.echo(json.dumps(answered, ensure_ascii=False), file=protocol_stdout())
        return 0

    @app.command("wakes")
    def wakes_command(
        context: typer.Context,
        context_id: str | None = CONTEXT_ID_OPTION,
        since: Annotated[str | None, since_option] = None,
        limit: int = typer.Option(100, "--limit", min=1, max=10_000),
    ) -> int:
        """Print why each inference was admitted and what it did.

        The totals cover the window; the rows are its newest inferences.
        """
        return run(context, "wakes", context_id, since, limit)

    @app.command("maintenance")
    def maintenance_command(
        context: typer.Context,
        context_id: str | None = CONTEXT_ID_OPTION,
        since: Annotated[str | None, since_option] = None,
        limit: int = typer.Option(100, "--limit", min=1, max=10_000),
    ) -> int:
        """Print the context size around each Maintenance and what was read back."""
        return run(context, "maintenance", context_id, since, limit)
