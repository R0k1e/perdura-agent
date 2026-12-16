from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from perdura.cli.command_declarations import DeclaredCommandGroup
from perdura.cli.compositions import (
    ATTACH_TO_RUNNING_HOST,
    CLI_VERSION,
    DASHBOARD_INSTALLATION_CHECK,
    RUN_APPLICATION_HOST,
    RUN_STATUS,
    START_APPLICATION_HOST,
    STOP_APPLICATION_HOST,
    UPDATE_SUMMARY,
)
from perdura.cli.context import CliDependencies, CliInvocationFactory
from perdura.cli.host_supervisor import HostLaunch
from perdura.cli.process_logging import configure_process_logging
from perdura.cli.protocol_stdout import reserve_protocol_stdout
from perdura.cli.version_switch import (
    SourceCheckout,
    VersionSwitch,
    switch_source_version,
)
from perdura.contracts.dashboard.access import DEFAULT_DASHBOARD_PORT
from perdura.contracts.update_surface import ProductUpdateStatus
from perdura.primitive.logging import PERDURA_LOG_LEVEL_ENV, LogLevel
from perdura.primitive.startup_collection import release_process_startup
from typer._click import exceptions as click_exceptions

if TYPE_CHECKING:
    from perdura.app.update_models import GuidedUpgradePlan, ProductUpdateSummary

_HELP_OPTION_NAMES = {"help_option_names": ["-h", "--help"]}

INSTANCE_OPTION = typer.Option(
    None,
    "--instance",
    file_okay=False,
    dir_okay=True,
    help="Select the local Perdura Instance directory.",
)

PORT_OPTION = typer.Option(
    None,
    "--port",
    help=f"Port for the dashboard server. Defaults to PERDURA_DASHBOARD_PORT, else {DEFAULT_DASHBOARD_PORT}.",
)
DEBUG_OPTION = typer.Option(
    False,
    "--debug",
    help="Raise the log level to DEBUG, including the sandbox boot trace.",
)
OPEN_OPTION = typer.Option(
    True,
    "--open/--no-open",
    help="Print a single-use Dashboard sign-in URL once ready and open it in your browser. --no-open only prints the URL.",
)
STOP_ON_STDIN_EOF_OPTION = typer.Option(
    False,
    "--stop-on-stdin-eof",
    help="Stop gracefully when standard input, which must be a pipe, reaches end of file. For a supervising app that holds the pipe's write end for its whole life, so the Runtime stops however that app ends.",
)
CHECK_AND_STOP_OPTION = typer.Option(
    False,
    "--check-and-stop",
    help="Start, open every Context of the Instance once, print the result as JSON and stop. Exits 1 when a Context cannot open. perdura update uses it to confirm an installed version.",
)
HOST_LAUNCH_OPTION = typer.Option(
    None,
    "--host-launch",
    hidden=True,
    help="Run as the Host child of a supervising perdura start; never typed by a person.",
)
HOST_READY_FD_OPTION = typer.Option(
    None,
    "--host-ready-fd",
    hidden=True,
    help="The descriptor a supervised Host child writes one byte to once it is ready.",
)
PATHS_PORT_OPTION = typer.Option(
    None,
    "--port",
    help=f"Port to use when rendering the dashboard URL. Defaults to the running Host's port, else PERDURA_DASHBOARD_PORT, else {DEFAULT_DASHBOARD_PORT}.",
)
STATUS_JSON_OPTION = typer.Option(
    False,
    "--json",
    help="Print the full status as one JSON object instead of the summary.",
)
UPDATE_CHECK_OPTION = typer.Option(
    False,
    "--check",
    help="Check current/latest versions and print the chosen upgrade path without executing it.",
)
UPDATE_YES_OPTION = typer.Option(
    False,
    "--yes",
    help="Execute the chosen upgrade path without an interactive confirmation prompt.",
)
UPDATE_ROLLBACK_OPTION = typer.Option(
    False,
    "--rollback",
    help="Return the checkout to the version the last successful update or rollback left, keeping this Instance's current data. It also finishes restoring an update that did not finish.",
)


@dataclass(frozen=True)
class CliUpdatePlan:
    label: str
    summary: str
    checkout: SourceCheckout


def require_stdin_lifeline() -> None:
    """Refuse a lifeline that cannot reach end of file when its holder ends."""

    mode = os.fstat(0).st_mode
    if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
        return
    raise ValueError(
        "Perdura cannot start: --stop-on-stdin-eof needs standard input to be a "
        f"pipe or a socket its supervising parent holds; it is {_file_kind(mode)}."
    )


def _file_kind(mode: int) -> str:
    if stat.S_ISCHR(mode):
        return "a character device (a terminal or /dev/null)"
    if stat.S_ISREG(mode):
        return "a regular file"
    if stat.S_ISDIR(mode):
        return "a directory"
    return f"of file mode {stat.S_IFMT(mode):#o}"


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


def _dependencies(context: typer.Context) -> CliDependencies:
    dependencies = context.find_root().obj
    if not isinstance(dependencies, CliDependencies):
        raise RuntimeError("CLI dependencies are unavailable")
    return dependencies


def apply_debug_env(debug: bool) -> None:
    if not debug:
        return
    # --debug is the CLI spelling of the process-tree log level, so it is
    # projected onto the one environment representation every process reads.
    os.environ[PERDURA_LOG_LEVEL_ENV] = LogLevel.DEBUG.value


@app.command("start")
def start_command(
    context: typer.Context,
    port: int | None = PORT_OPTION,
    debug: bool = DEBUG_OPTION,
    open_browser: bool = OPEN_OPTION,
    stop_on_stdin_eof: bool = STOP_ON_STDIN_EOF_OPTION,
    check_and_stop: bool = CHECK_AND_STOP_OPTION,
    host_launch: HostLaunch | None = HOST_LAUNCH_OPTION,
    host_ready_fd: int | None = HOST_READY_FD_OPTION,
) -> int:
    """Start the dashboard and public SDK application host."""
    # Set before the server boots so the deferred `perdura.api.http.app` import
    # (uvicorn import string) sees the resolved level. The Host child inherits it.
    dependencies = _dependencies(context)
    apply_debug_env(debug)
    try:
        if stop_on_stdin_eof:
            require_stdin_lifeline()
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    # A check is one start of this version's own Host, in this process; it is
    # never restarted and never attaches to another Host. A supervised child
    # is the Host its supervisor started.
    if host_launch is not None or check_and_stop:
        issue = dependencies.compositions.resolve(DASHBOARD_INSTALLATION_CHECK)()
        if issue is not None:
            typer.echo(f"{issue} Reinstall Perdura with its Dashboard build.", err=True)
            if check_and_stop:
                return 1
        configure_process_logging(instance_dir=dependencies.store_root)
        return dependencies.compositions.resolve(RUN_APPLICATION_HOST)(
            port=port,
            stop_on_stdin_eof=stop_on_stdin_eof,
            open_browser=open_browser,
            check_and_stop=check_and_stop,
            launch=host_launch,
            ready_fd=host_ready_fd,
        )
    # The supervisor writes no Host log: only its Host child owns that file.
    configure_process_logging()
    attached = dependencies.compositions.resolve(ATTACH_TO_RUNNING_HOST)(
        instance_root=dependencies.store_root,
        open_browser=open_browser,
    )
    if attached is not None:
        return attached
    return dependencies.compositions.resolve(START_APPLICATION_HOST)(
        port=port,
        stop_on_stdin_eof=stop_on_stdin_eof,
        open_browser=open_browser,
    )


@app.command("stop")
def stop_command(context: typer.Context) -> int:
    """Stop the Host supervisor for this Instance and wait for shutdown."""
    return _dependencies(context).compositions.resolve(STOP_APPLICATION_HOST)()


@app.command("status")
def status_command(
    context: typer.Context,
    port: int | None = PATHS_PORT_OPTION,
    json_output: bool = STATUS_JSON_OPTION,
) -> int:
    """Print a short summary of this Instance and its Host."""
    with reserve_protocol_stdout():
        return _dependencies(context).compositions.resolve(RUN_STATUS)(
            port=port, json_output=json_output
        )


def _discover_repo_root() -> Path | None:
    current_path = Path(__file__).resolve()
    for parent in current_path.parents:
        install_script = parent / "scripts" / "install.sh"
        package_manifest = parent / "packages" / "perdura" / "pyproject.toml"
        if install_script.is_file() and package_manifest.is_file():
            return parent
    return None


def _repo_checkout_update_plan() -> CliUpdatePlan | None:
    repo_root = _discover_repo_root()
    if repo_root is None:
        return None
    git_executable = shutil.which("git")
    bash_executable = shutil.which("bash")
    if git_executable is None or bash_executable is None:
        return None
    return CliUpdatePlan(
        label="repo-checkout",
        summary="Pull the tracked checkout and rerun the non-privileged installer, keeping a way back.",
        checkout=SourceCheckout(
            root=repo_root, git=git_executable, bash=bash_executable
        ),
    )


def resolve_cli_update_plan() -> CliUpdatePlan | None:
    return _repo_checkout_update_plan()


def _print_update_summary(
    summary: ProductUpdateSummary,
    plan: CliUpdatePlan | None,
    *,
    needs_repair: bool,
) -> None:
    print(f"Current version: {summary.current_product_version}")
    if summary.latest_product_version is not None:
        latest_version = summary.latest_product_version
    elif summary.status is ProductUpdateStatus.UNPUBLISHED:
        latest_version = "none"
    else:
        latest_version = "unknown"
    print(f"Latest version: {latest_version}")
    print(f"Status: {summary.status}")
    print(summary.detail)
    has_upgrade = summary.status is ProductUpdateStatus.AVAILABLE
    if not has_upgrade and not needs_repair:
        return
    if plan is None:
        print("Chosen path: guided-upgrade")
        return
    print(f"Chosen path: {plan.label}")
    pull_steps = (shlex.join(plan.checkout.pull_command()),) if has_upgrade else ()
    print(
        plan.summary
        if has_upgrade
        else "Repair the installed checkout at its current revision."
    )
    steps = (
        "For a change or repair, stop any running Host and snapshot this Instance's stores.",
        *pull_steps,
        shlex.join(plan.checkout.install_command()),
        "Start the installed version on this Instance and open every Context. If "
        "any step fails, restore the snapshot and reinstall the previous commit.",
    )
    for index, step in enumerate(steps, start=1):
        print(f"Step {index}: {step}")


def _print_guided_upgrade(plan: GuidedUpgradePlan) -> None:
    print(plan.title)
    print(plan.summary)
    for step in plan.steps:
        print(f"- {step}")
    if plan.primary_command is not None:
        print(f"Primary command: {plan.primary_command}")
    if plan.primary_url is not None:
        print(f"Docs: {plan.primary_url}")


def run_update(
    dependencies: CliDependencies,
    *,
    check_only: bool,
    yes: bool,
    rollback: bool,
) -> int:
    if rollback:
        return _run_rollback(dependencies, check_only=check_only, yes=yes)
    current_version = dependencies.compositions.resolve(CLI_VERSION)()
    summary = dependencies.compositions.resolve(UPDATE_SUMMARY)(
        current_backend_version=current_version,
    )
    plan = resolve_cli_update_plan()
    issues = (
        ()
        if plan is None
        else tuple(
            issue
            for issue in (
                plan.checkout.installed_version_issue(summary.current_product_version),
                dependencies.compositions.resolve(DASHBOARD_INSTALLATION_CHECK)(),
            )
            if issue is not None
        )
    )
    _print_update_summary(summary, plan, needs_repair=bool(issues))
    for issue in issues:
        typer.echo(f"Local installation: {issue}")
    if check_only:
        if summary.status is ProductUpdateStatus.AVAILABLE:
            _print_guided_upgrade(summary.guided_upgrade)
        return int(summary.status is ProductUpdateStatus.UNKNOWN or bool(issues))
    pull_release = summary.status is ProductUpdateStatus.AVAILABLE
    if not pull_release and not issues:
        return int(summary.status is ProductUpdateStatus.UNKNOWN)
    if plan is None:
        _print_guided_upgrade(summary.guided_upgrade)
        return 1
    if not yes and not _confirmed("Execute this update path now?"):
        return 1
    return switch_source_version(
        plan.checkout,
        instance_root=dependencies.store_root,
        switch=VersionSwitch.UPDATE if pull_release else VersionSwitch.REPAIR,
        repair_installation=bool(issues),
    )


def _confirmed(question: str) -> bool:
    try:
        confirmed = sys.stdin.isatty() and typer.confirm(question, default=True)
    except click_exceptions.Abort:
        confirmed = False
    if not confirmed:
        print(
            json.dumps({"status": "cancelled", "code": "update_cancelled"}),
            file=sys.stderr,
        )
    return confirmed


def _run_rollback(dependencies: CliDependencies, *, check_only: bool, yes: bool) -> int:
    if check_only:
        print("--rollback cannot be combined with --check.", file=sys.stderr)
        return 2
    plan = resolve_cli_update_plan()
    if plan is None:
        print(
            "Rollback switches a source checkout; this installation is not one.",
            file=sys.stderr,
        )
        return 1
    if not yes and not _confirmed("Return to the previous version now?"):
        return 1
    return switch_source_version(
        plan.checkout,
        instance_root=dependencies.store_root,
        switch=VersionSwitch.ROLLBACK,
    )


@app.command("update")
def update_command(
    context: typer.Context,
    check_only: bool = UPDATE_CHECK_OPTION,
    yes: bool = UPDATE_YES_OPTION,
    rollback: bool = UPDATE_ROLLBACK_OPTION,
) -> int:
    """Check for a newer Perdura release and execute a supported local upgrade path."""
    return run_update(
        _dependencies(context), check_only=check_only, yes=yes, rollback=rollback
    )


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
