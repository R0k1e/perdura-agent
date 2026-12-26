"""Compose the HTTP service in the CLI process that runs the Host."""

from __future__ import annotations

import os
from contextlib import suppress
from functools import partial
from pathlib import Path

import typer
from loguru import logger
from perdura.bootstrap.http_server import (
    installed_dashboard_issue,
    listener_hosts,
    log_bind_selection,
    run_server_on_hosts,
)
from perdura.cli.browser_launch import launch_dashboard_when_ready
from perdura.cli.composition.startup import dashboard_sign_in_url, require_uv_on_path
from perdura.cli.host_supervisor import HostLaunch
from perdura.cli.process_logging import configure_process_logging
from perdura.infra.config.paths import current_instance_selection
from perdura.infra.config.sdk_environment import configure_host_sdk_environment
from perdura.infra.diagnostics.loop_watchdog import install_faulthandler
from perdura.infra.persistence.instance.upgrade_backup import (
    backup_announcement,
    mark_backup_announced,
    unannounced_backup,
)
from perdura.infra.process.process_liveness import capture_process_identity
from perdura.infra.runtime.host_restart import (
    HOST_RESTART_EXIT_STATUS,
    adopt_host_restart,
    host_restart_text,
)
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from perdura.infra.transport.remote_access.access import (
    dashboard_port_from_environment,
    select_bind_host,
)


def _report_ready(ready_fd: int) -> None:
    """Tell the supervisor this Host became ready, once."""

    try:
        # A supervisor that is gone also closed this Host's lifeline, which
        # stops it; there is nobody left to tell.
        with suppress(BrokenPipeError):
            os.write(ready_fd, b"\0")
    finally:
        os.close(ready_fd)


def _announce_backup(instance_dir: Path) -> None:
    """Tell the person once where the backup of a conversion lies."""

    try:
        backup = unannounced_backup(instance_dir)
        if backup is not None:
            typer.echo(backup_announcement(instance_dir, backup), err=True)
            mark_backup_announced(instance_dir)
    except (OSError, ValueError) as error:
        # The Host is ready; `perdura status` names the backup as well.
        logger.warning("[upgrade] the backup was not announced: {}", error)


def run_application_host(
    *,
    port: int | None,
    stop_on_stdin_eof: bool,
    open_browser: bool,
    check_and_stop: bool,
    launch: HostLaunch | None,
    ready_fd: int | None,
) -> int:
    """Serve one Host in this process until it stops; return its exit status.

    ``launch`` names which start of a supervised Host this is; None is a Host
    nobody supervises, such as an update's check. ``ready_fd`` receives one
    byte once the Host is ready.
    """

    issue = installed_dashboard_issue()
    if issue is not None:
        typer.echo(f"{issue} Reinstall Perdura with its Dashboard build.", err=True)
        if check_and_stop:
            return 1
    instance_selection = current_instance_selection()
    if instance_selection is None:
        raise RuntimeError("CLI Instance selection is unavailable")
    configure_process_logging(instance_dir=instance_selection.paths.instance_dir)
    configure_host_sdk_environment()
    require_uv_on_path()
    if port is None:
        port = dashboard_port_from_environment()
    selection = select_bind_host(port=port)
    install_faulthandler()
    if launch is not None:
        process = capture_process_identity(os.getpid())
        if process is None:
            raise RuntimeError("The Host could not read its own process identity")
        adopted = adopt_host_restart(
            instance_selection.paths.instance_dir,
            process,
            restarted=launch is HostLaunch.RESTART,
        )
        if adopted is not None:
            logger.warning("[host] {}", host_restart_text(adopted))

    def publish_bound_port(bound_port: int) -> None:
        log_bind_selection(select_bind_host(port=bound_port))
        if not check_and_stop:
            launch_dashboard_when_ready(
                bound_port,
                sign_in_url=partial(
                    dashboard_sign_in_url,
                    instance_root=instance_selection.paths.instance_dir,
                    origin=f"http://127.0.0.1:{bound_port}",
                ),
                open_browser=open_browser,
            )

    def report_ready() -> None:
        _announce_backup(instance_selection.paths.instance_dir)
        if ready_fd is not None:
            _report_ready(ready_fd)

    served = run_server_on_hosts(
        listener_hosts(selection.host),
        paths=instance_selection.paths,
        shutdown_deadline=HOST_STOP_DEADLINE_SECONDS,
        port=port,
        stop_on_stdin_eof=stop_on_stdin_eof,
        check_and_stop=check_and_stop,
        on_bound=publish_bound_port,
        on_ready=None if check_and_stop else report_ready,
    )
    if served.restart is not None:
        return HOST_RESTART_EXIT_STATUS
    if not check_and_stop:
        return 0
    if served.report is None:
        return 1
    typer.echo(served.report.model_dump_json())
    return 1 if served.report.refused else 0
