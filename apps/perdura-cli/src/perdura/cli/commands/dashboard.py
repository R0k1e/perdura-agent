"""Open the selected running Instance's browser Dashboard without token entry."""

import httpx
import typer
from perdura.cli.compositions import OPEN_RUNNING_DASHBOARD
from perdura.cli.context import CliDependencies


def dashboard_command(
    context: typer.Context,
    open_browser: bool = typer.Option(
        True,
        "--open/--no-open",
        help="Open the sign-in URL in your browser. --no-open only prints the URL.",
    ),
) -> int:
    """Print and open a single-use sign-in URL for the running Host."""
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("Dashboard CLI dependencies are unavailable")
    try:
        return dependencies.compositions.resolve(OPEN_RUNNING_DASHBOARD)(
            instance_root=dependencies.store_root,
            open_browser=open_browser,
        )
    except (OSError, ValueError, httpx.HTTPError) as error:
        raise typer.BadParameter(
            "Dashboard sign-in requires the selected Instance Host to be running."
        ) from error
