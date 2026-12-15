"""Application-host startup composed for the CLI surface."""

from __future__ import annotations

import os
import sys
import webbrowser
from contextlib import suppress
from functools import partial
from pathlib import Path
from time import time
from uuid import uuid4

import httpx
import typer
from loguru import logger
from perdura.abi.execution.process_environment import capture_host_execution_snapshot
from perdura.bootstrap.http_server import (
    listener_hosts,
    log_bind_selection,
    run_server_on_hosts,
)
from perdura.cli.browser_launch import launch_dashboard_when_ready
from perdura.cli.composition.stop import supervisor_lock
from perdura.cli.host_supervisor import (
    HostLaunch,
    SupervisedHost,
    SupervisionEnd,
    supervise_host,
)
from perdura.contracts.dashboard.authentication import DashboardSignInCode
from perdura.infra.config.host_environment import (
    HostUvUnavailableError,
    guarantee_host_uv,
)
from perdura.infra.config.paths import current_instance_selection
from perdura.infra.config.sdk_environment import configure_host_sdk_environment
from perdura.infra.diagnostics.loop_watchdog import install_faulthandler
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.process.process_liveness import capture_process_identity
from perdura.infra.runtime.host_restart import (
    HOST_RESTART_EXIT_STATUS,
    HostRestart,
    HostRestartReason,
    adopt_host_restart,
    host_end_detail,
    host_restart_text,
    record_host_restart,
    record_stopped_restarting,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)
from perdura.infra.runtime.running_host import AttachKind, decide_attach
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from perdura.infra.transport.remote_access.access import (
    BindHostSelection,
    dashboard_port_from_environment,
    select_bind_host,
)
from perdura.infra.update_surface import resolve_product_version
from perdura.primitive.logging import HOST_LOG_RELATIVE_PATH
from perdura.primitive.startup_collection import release_process_startup

_DASHBOARD_SHUTDOWN_DEADLINE_SECONDS = HOST_STOP_DEADLINE_SECONDS


def _dashboard_sign_in_url(*, instance_root: Path, origin: str) -> str:
    token = InstanceApiToken(instance_root).read()
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        response = client.post(
            "/ui-api/v1/auth/sign-in-codes",
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": str(uuid4()),
            },
        )
    if response.status_code != 200:
        raise ValueError("The running Host could not create a Dashboard sign-in URL.")
    code = DashboardSignInCode.model_validate_json(response.content).code
    url = f"{origin}/dashboard/ui#code={code}"
    typer.echo(f"Dashboard: {url}")
    return url


def _running_host_sign_in_url(
    *, instance_root: Path, origin: str, holder: InstanceLockHolder
) -> str:
    try:
        return _dashboard_sign_in_url(instance_root=instance_root, origin=origin)
    except FileNotFoundError:
        raise SystemExit(
            f"The running Host's Instance data at {instance_root} is gone. "
            f"Stop the Host (pid {holder.pid}), then start Perdura again."
        ) from None
    except httpx.TransportError as error:
        raise SystemExit(
            f"The running Host (pid {holder.pid}) holds this Instance but did not "
            f"answer at {origin} ({type(error).__name__}). "
            "Wait for it to finish starting, or stop it."
        ) from None


def open_running_dashboard(*, instance_root: Path, open_browser: bool) -> int:
    holder = InstanceLock.read_live_holder(instance_lock_path(instance_root))
    if holder is None or holder.listen_origin is None:
        raise ValueError("Start the Instance Host before opening its Dashboard.")
    url = _running_host_sign_in_url(
        instance_root=instance_root, origin=holder.listen_origin, holder=holder
    )
    if open_browser:
        webbrowser.open(url)
    return 0


def select_cli_bind_host(
    *,
    port: int,
) -> BindHostSelection:
    return select_bind_host(port=port)


def attach_to_running_host(*, instance_root: Path, open_browser: bool) -> int | None:
    decision = decide_attach(
        instance_root=instance_root,
        product_version=resolve_product_version(),
    )
    if decision.kind is AttachKind.ABSENT:
        return None
    if decision.kind is AttachKind.MISMATCH:
        holder = decision.holder
        version = "unknown" if holder is None else holder.product_version
        pid = "unknown" if holder is None else holder.pid
        raise SystemExit(
            f"Perdura {version} is already running (pid {pid}). "
            "Quit it before starting this version."
        )
    origin = decision.origin
    holder = decision.holder
    if origin is None or holder is None:
        raise RuntimeError("An attach decision names its holder and origin")
    typer.echo(f"Perdura is already running at {origin}")
    url = _running_host_sign_in_url(
        instance_root=instance_root, origin=origin, holder=holder
    )
    if open_browser:
        webbrowser.open(url)
    return 0


def _require_uv_on_path() -> None:
    """Refuse a start whose PATH has no uv in one line, before the Host composes."""

    try:
        guarantee_host_uv(capture_host_execution_snapshot(os.environ))
    except HostUvUnavailableError:
        raise SystemExit(
            "Perdura cannot start because uv is not on PATH: open a new terminal "
            "so the PATH line the installer added to your shell profile (between "
            "the '# >>> perdura tool path >>>' markers) takes effect, or add the "
            "directories on that line to PATH."
        ) from None


def start_cli_application_host(
    *,
    port: int | None,
    stop_on_stdin_eof: bool,
    open_browser: bool,
) -> int:
    """Supervise the Host child: start it again until it stops ordinarily."""

    _require_uv_on_path()
    instance_selection = current_instance_selection()
    if instance_selection is None:
        raise RuntimeError("CLI Instance selection is unavailable")
    instance_dir = instance_selection.paths.instance_dir

    def host_command(launch: HostLaunch, ready_fd: int) -> list[str]:
        # The browser opens for the first start only; a restart prints its URL.
        opens = open_browser and launch is HostLaunch.INITIAL
        return [
            sys.executable,
            "-m",
            "perdura",
            "--instance",
            str(instance_dir),
            "start",
            "--open" if opens else "--no-open",
            "--stop-on-stdin-eof",
            *(() if port is None else ("--port", str(port))),
            "--host-launch",
            launch.value,
            "--host-ready-fd",
            str(ready_fd),
        ]

    def record_death(exit_status: int) -> None:
        # The Host could not say why; how it ended is what is known.
        record_host_restart(
            instance_dir,
            HostRestart(
                reason=HostRestartReason.HOST_ENDED,
                detail=host_end_detail(exit_status),
                requested_at=time(),
                exit_status=exit_status,
            ),
        )

    # Supervision allocates nothing the startup pause protects.
    release_process_startup()
    with supervisor_lock(instance_dir):
        supervised = supervise_host(
            host_command, hand_on_stdin=stop_on_stdin_eof, on_host_died=record_death
        )
    if supervised.end is SupervisionEnd.RESTART_LOOP:
        raise SystemExit(_restart_loop_statement(instance_dir, supervised))
    return supervised.exit_status


def _restart_loop_statement(instance_dir: Path, supervised: SupervisedHost) -> str:
    stopped = record_stopped_restarting(
        instance_dir, restarts=supervised.restarts, at=time()
    )
    statement = (
        f"perdura start stopped restarting the Host after {supervised.restarts} "
        "restarts that each came soon after a start."
        if stopped is None
        else host_restart_text(stopped)
    )
    return f"{statement} Its log is {instance_dir / HOST_LOG_RELATIVE_PATH}."


def _report_ready(ready_fd: int) -> None:
    """Tell the supervisor this Host became ready, once."""

    try:
        # A supervisor that is gone also closed this Host's lifeline, which
        # stops it; there is nobody left to tell.
        with suppress(BrokenPipeError):
            os.write(ready_fd, b"\0")
    finally:
        os.close(ready_fd)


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

    configure_host_sdk_environment()
    _require_uv_on_path()
    if port is None:
        port = dashboard_port_from_environment()
    selection = select_cli_bind_host(port=port)
    instance_selection = current_instance_selection()
    if instance_selection is None:
        raise RuntimeError("CLI Instance selection is unavailable")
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
        log_bind_selection(select_cli_bind_host(port=bound_port))
        if not check_and_stop:
            launch_dashboard_when_ready(
                bound_port,
                sign_in_url=partial(
                    _dashboard_sign_in_url,
                    instance_root=instance_selection.paths.instance_dir,
                    origin=f"http://127.0.0.1:{bound_port}",
                ),
                open_browser=open_browser,
            )

    served = run_server_on_hosts(
        listener_hosts(selection.host),
        paths=instance_selection.paths,
        shutdown_deadline=_DASHBOARD_SHUTDOWN_DEADLINE_SECONDS,
        port=port,
        stop_on_stdin_eof=stop_on_stdin_eof,
        check_and_stop=check_and_stop,
        on_bound=publish_bound_port,
        on_ready=None if ready_fd is None else partial(_report_ready, ready_fd),
    )
    if served.restart is not None:
        return HOST_RESTART_EXIT_STATUS
    if not check_and_stop:
        return 0
    if served.report is None:
        return 1
    typer.echo(served.report.model_dump_json())
    return 1 if served.report.refused else 0


__all__ = [
    "attach_to_running_host",
    "run_application_host",
    "select_cli_bind_host",
    "start_cli_application_host",
]
