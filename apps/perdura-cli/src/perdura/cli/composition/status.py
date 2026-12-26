"""`perdura status` operator/runtime status summary."""

from __future__ import annotations

import json
from enum import StrEnum
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path

import httpx
import typer
from perdura.cli.composition.status_snapshot import (
    CliStatusSnapshot,
    read_cli_status_snapshot,
)
from perdura.cli.protocol_stdout import protocol_stdout
from perdura.contracts.dashboard.access import DEFAULT_DASHBOARD_PORT
from perdura.infra.persistence.instance.store_layout import (
    instance_upgrade_backup_root,
)
from perdura.infra.persistence.instance.upgrade_backup import (
    RetainedUpgradeData,
    described_limits,
    described_size,
    described_time,
    described_version,
    retained_upgrade_data,
)
from perdura.infra.process.process_liveness import capture_process_identity
from perdura.infra.runtime.host_restart import (
    HostRestart,
    host_restart_of,
    host_restart_text,
    unanswered_stop,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLockHolder,
    InstanceLockObservation,
    InstanceLockState,
)
from perdura.infra.runtime.sandbox_mode import read_host_sandbox_mode
from perdura.infra.setup.runtime_checks import inspect_instance_store
from perdura.infra.setup.unavailable_contexts import (
    UnavailableContexts,
    unavailable_contexts,
)
from perdura.infra.transport.remote_access.access import (
    LOCALHOST_IPV4,
    dashboard_ui_url,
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


def resolve_cli_version() -> str:
    try:
        return package_version("perdura")
    except PackageNotFoundError:
        return "unknown"


# How long status waits for the holding Host's liveness answer; a Host that
# takes longer is reported as not answering, never as absent.
HOST_HEALTH_READ_SECONDS = 10.0


class HostHealth(StrEnum):
    """What the Host holding the Instance answers, beside who holds it."""

    RUNNING = "running"
    NOT_ANSWERING = "not_answering"
    NOT_RUNNING = "not_running"
    UNKNOWN = "unknown"


def _host_health(ownership: InstanceLockObservation) -> HostHealth:
    """Ownership comes from the lock; only a holder's liveness is read over HTTP."""

    if ownership.state is InstanceLockState.NOT_HELD:
        return HostHealth.NOT_RUNNING
    holder = ownership.holder
    if ownership.state is InstanceLockState.UNKNOWN or holder is None:
        return HostHealth.UNKNOWN
    if holder.listen_origin is None:
        return HostHealth.NOT_ANSWERING
    try:
        with httpx.Client(
            base_url=holder.listen_origin,
            timeout=HOST_HEALTH_READ_SECONDS,
            trust_env=False,
        ) as client:
            response = client.get("/health")
    except httpx.HTTPError:
        return HostHealth.NOT_ANSWERING
    if response.status_code != httpx.codes.OK:
        return HostHealth.NOT_ANSWERING
    try:
        answered = response.json()
    except ValueError:
        return HostHealth.NOT_ANSWERING
    if isinstance(answered, dict) and answered.get("status") == "ok":
        return HostHealth.RUNNING
    return HostHealth.NOT_ANSWERING


def _sandbox_status(
    instance_dir: Path, holder: InstanceLockHolder | None
) -> dict[str, object]:
    """The mode the live Host resolved; unknown when no Host holds the Instance."""

    mode = (
        None
        if holder is None
        else read_host_sandbox_mode(instance_dir, runtime_id=holder.runtime_id)
    )
    if mode is None:
        return {"state": "unknown"}
    return {
        "state": "active" if mode.active else "inactive",
        "backend": mode.backend,
        "reason": mode.reason,
    }


def _host_restart(
    instance_dir: Path, holder: InstanceLockHolder | None
) -> HostRestart | None:
    """Why the live Host was started again, or a stop no Host has stated yet."""

    if holder is None:
        return unanswered_stop(instance_dir)
    return host_restart_of(instance_dir, capture_process_identity(holder.pid))


def status_command(
    port: int | None = PATHS_PORT_OPTION,
    json_output: bool = STATUS_JSON_OPTION,
) -> int:
    """Print a short summary of this Instance and its Host."""
    snapshot = read_cli_status_snapshot(port=port)
    paths = snapshot.paths
    holder = snapshot.ownership.holder
    version = resolve_cli_version()
    health = _host_health(snapshot.ownership)
    sandbox = _sandbox_status(paths.instance_dir, holder)
    restart = _host_restart(paths.instance_dir, holder)
    # Read now, not at install: whether this build opens the Instance store.
    store, inspection = inspect_instance_store(paths.instance_dir)
    unavailable = (
        None
        if inspection is None
        else unavailable_contexts(inspection, host_serves=health is HostHealth.RUNNING)
    )
    next_step = None if unavailable is None else _next_step(unavailable, holder)
    retained = retained_upgrade_data(paths.instance_dir)
    stream = protocol_stdout()
    if not json_output:
        store_line = store.status.value + (
            "" if store.fix is None else f"; {store.fix}"
        )
        if unavailable is not None:
            store_line = f"{unavailable.sentence}; {next_step}"
        for line in _summary_lines(
            snapshot, version, health, sandbox, store_line, restart, retained
        ):
            print(line, file=stream)
        return 0
    payload = {
        "version": version,
        "instance_dir": str(paths.instance_dir),
        "config_path": str(paths.config_path),
        "host": {
            **snapshot.ownership.model_dump(mode="json", exclude_none=True),
            "health": health.value,
            "restart": (
                None
                if restart is None
                else restart.model_dump(mode="json", exclude={"restarted_process"})
            ),
        },
        "dashboard": {
            "url": snapshot.bind_selection.dashboard_url,
            "host": snapshot.bind_selection.host,
            "access_scope": snapshot.bind_selection.scope.value,
            "warning": snapshot.bind_selection.warning,
            "setup_url": dashboard_ui_url(LOCALHOST_IPV4, snapshot.dashboard_port),
            "running_origin": None if holder is None else holder.listen_origin,
        },
        "sandbox": sandbox,
        "instance_store": store.model_dump(mode="json", exclude_none=True),
        "upgrade_backup": _upgrade_backup(paths.instance_dir, retained),
        "remote_access": snapshot.remote_access.model_dump(mode="json"),
    }
    if unavailable is not None:
        payload["unavailable_contexts"] = {
            **unavailable.model_dump(mode="json"),
            "next_step": next_step,
        }
    print(json.dumps(payload, indent=2), file=stream)
    return 0


def _next_step(
    unavailable: UnavailableContexts, holder: InstanceLockHolder | None
) -> str:
    origin = None if holder is None else holder.listen_origin
    if origin is None:
        return (
            "start Perdura, then `perdura context list --connect <its address>` "
            "names each with the cause"
        )
    listed = f"`perdura context list --connect {origin}` names each with the cause"
    if unavailable.not_upgraded:
        return (
            f"{listed}; restart Perdura to try their upgrade again, and read the "
            "Host log if it fails again"
        )
    return listed


_REMOVE_BACKUP = "perdura update --remove-backup"


def _upgrade_backup(
    instance_dir: Path, retained: RetainedUpgradeData
) -> dict[str, object] | None:
    """The retained copies of the Instance, or None when there is none."""

    if retained.backup is None and not retained.set_aside:
        return None
    return {
        "directory": (
            None
            if retained.backup is None
            else str(instance_upgrade_backup_root(instance_dir))
        ),
        "from": None if retained.backup is None else described_version(retained.backup),
        "taken_at": None if retained.backup is None else retained.backup.taken_at,
        # None: the list of Contexts could not be read.
        "missing_contexts": (
            None
            if retained.backup is None or retained.backup.missing is None
            else [context.model_dump() for context in retained.backup.missing]
        ),
        "secrets_in_keyring": (
            retained.backup is not None and retained.backup.secrets_in_keyring
        ),
        "left_out": (
            []
            if retained.backup is None
            else [path.as_posix() for path in retained.backup.left_out]
        ),
        "set_aside": [str(path) for path in retained.set_aside],
        "size_bytes": retained.size_bytes,
        "remove_command": _REMOVE_BACKUP,
    }


def _upgrade_backup_lines(
    instance_dir: Path, retained: RetainedUpgradeData
) -> tuple[str, ...]:
    if retained.backup is None and not retained.set_aside:
        return ()
    kept = (
        ()
        if retained.backup is None
        else (
            f"the Instance as {described_version(retained.backup)} left it on "
            f"{described_time(retained.backup)}",
        )
    ) + tuple(f"what was set aside in {path}" for path in retained.set_aside)
    limits = (
        None
        if retained.backup is None
        else described_limits(instance_dir, retained.backup)
    )
    return (
        f"Backup: {' and '.join(kept)}, {described_size(retained.size_bytes)}; "
        f"remove with: {_REMOVE_BACKUP}" + ("" if limits is None else f". {limits}"),
    )


def _summary_lines(
    snapshot: CliStatusSnapshot,
    version: str,
    health: HostHealth,
    sandbox: dict[str, object],
    store_line: str,
    restart: HostRestart | None,
    retained: RetainedUpgradeData,
) -> tuple[str, ...]:
    """The readable summary: one labelled line per fact `--json` carries in full."""

    holder = snapshot.ownership.holder
    host = health.value.replace("_", " ")
    if holder is not None:
        host += f" (pid {holder.pid})"
        if holder.listen_origin is not None:
            host += f" at {holder.listen_origin}"
    backend = sandbox.get("backend")
    sandbox_line = f"{sandbox['state']}" + ("" if backend is None else f" ({backend})")
    remote = snapshot.remote_access.reason.kind.value.replace("-", " ")
    restarted = (
        () if restart is None else (f"Host restart: {host_restart_text(restart)}",)
    )
    return (
        f"Perdura {version}",
        f"Host: {host}",
        *restarted,
        f"Dashboard: {snapshot.bind_selection.dashboard_url}",
        f"Instance: {snapshot.paths.instance_dir}",
        f"Sandbox: {sandbox_line}",
        f"Instance store: {store_line}",
        *_upgrade_backup_lines(snapshot.paths.instance_dir, retained),
        f"Remote access: {remote}",
    )
