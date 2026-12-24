from __future__ import annotations

from pathlib import Path

import typer
from perdura.cli.command_declarations import DeclaredCommandGroup
from perdura.cli.context import CliInvocationFactory
from perdura.cli.process_logging import configure_process_logging
from perdura.primitive.startup_collection import release_process_startup
from typer._click import exceptions as click_exceptions

_HELP_OPTION_NAMES = {"help_option_names": ["-h", "--help"]}

INSTANCE_OPTION = typer.Option(
    None,
    "--instance",
    file_okay=False,
    dir_okay=True,
    help="Select the local Perdura Instance directory.",
)

app = typer.Typer(
    cls=DeclaredCommandGroup,
    add_completion=False,
    context_settings=_HELP_OPTION_NAMES,
    invoke_without_command=False,
    no_args_is_help=True,
)


@app.callback()
def select_instance(
    context: typer.Context,
    instance: Path | None = INSTANCE_OPTION,
) -> None:
    """Perdura, your personal Agent. It keeps working on what you delegate, brings back results, and comes to you when your input is needed. Operate one explicitly selected Perdura Instance."""
    invocation_factory = context.find_root().obj
    if not isinstance(invocation_factory, CliInvocationFactory):
        raise RuntimeError("CLI invocation factory is unavailable")
    dependencies, close_selection = invocation_factory.open(
        explicit_instance=instance, invocation_dir=Path.cwd()
    )
    context.call_on_close(close_selection)
    context.find_root().obj = dependencies
    # A Host holds the startup pause until it is ready; every other command is
    # steady as soon as its Instance is selected.
    if context.invoked_subcommand != "start":
        release_process_startup()


def main(
    argv: list[str] | None = None,
    *,
    invocation_factory: CliInvocationFactory,
) -> int:
    configure_process_logging()
    # typer >= 0.26 vendors click as `typer._click`, so the exceptions the app
    # raises are the vendored classes, not the standalone `click` package's.
    try:
        result = app(
            args=argv,
            prog_name="perdura",
            standalone_mode=False,
            obj=invocation_factory,
        )
    except click_exceptions.NoArgsIsHelpError as exc:
        # Repo CLI contract: bare `perdura` prints help and exits successfully
        # (see tests/unit/test_cli_entrypoint.py). typer >= 0.26 raises
        # NoArgsIsHelpError here instead of Exit(0).
        exc.show()
        return 0
    except click_exceptions.ClickException as exc:
        exc.show()
        return exc.exit_code
    except click_exceptions.Exit as exc:
        return exc.exit_code
    if result is None:
        return 0
    return int(result)
