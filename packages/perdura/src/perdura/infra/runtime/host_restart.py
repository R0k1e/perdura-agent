"""Why a Host was started again, and which Host that start became.

A Host that meets a condition it cannot recover in its own process stops
through its ordinary shutdown and ends with ``HOST_RESTART_EXIT_STATUS``, after
recording its reason; a Host that ends any other unasked way is recorded by
``perdura start`` with how it ended. A person who installs a Plugin's
dependencies asks for the same stop. Either way ``perdura start`` starts a new
Host, and when restarts keep coming soon after each start it stops and records
that too. The record sits beside the Instance lock, outside the Instance root,
so it survives an Instance directory that was lost or replaced.

The Host started because of the record stamps its own process identity on it,
and a reader states the record only while that exact process holds the
Instance: a later start by a person states none. A Host started after
supervision stopped states that stop the same way; until one is started,
``perdura status`` states the stop on its own.
"""

from __future__ import annotations

import signal
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Final

from perdura.infra.process.process_liveness import ProcessIdentity, same_process
from perdura.infra.process.stored_process_identity import StoredProcessIdentity
from perdura.primitive.durable_io import PublicationMode, write_bytes
from pydantic import BaseModel, ConfigDict

# EX_TEMPFAIL: the Host ended because of a condition a new process clears.
HOST_RESTART_EXIT_STATUS: Final = 75


class HostRestartReason(StrEnum):
    """Why a Host was started again.

    ``PLUGIN_DEPENDENCIES_INSTALLED`` is asked for by a person: only a new
    Host declares what was installed. ``HOST_ENDED`` is an end nobody asked
    for, which only the supervisor sees. Every other member is a condition
    the Host cannot recover in its own process and reports itself.
    """

    PROCESS_BROKER_LOST = "process_broker_lost"
    INSTANCE_ROOT_LOST = "instance_root_lost"
    CONTROL_PLANE_FAULTED = "control_plane_faulted"
    PLUGIN_DEPENDENCIES_INSTALLED = "plugin_dependencies_installed"
    HOST_ENDED = "host_ended"


_REASON_TEXT: Final = {
    HostRestartReason.PROCESS_BROKER_LOST: "its process broker was lost",
    HostRestartReason.INSTANCE_ROOT_LOST: (
        "its Instance directory was lost or replaced"
    ),
    HostRestartReason.CONTROL_PLANE_FAULTED: "its Instance control plane faulted",
    HostRestartReason.PLUGIN_DEPENDENCIES_INSTALLED: (
        "a Plugin's dependencies were installed"
    ),
    HostRestartReason.HOST_ENDED: "the Host process ended unexpectedly",
}


class HostRestart(BaseModel):
    """The last start that followed another Host's end, and how supervision went on.

    ``exit_status`` is how the supervisor saw the Host end when it ended
    unasked: a negative value is the signal that ended it.
    ``stopped_restarting_at`` and ``restarts`` are set once supervision stopped
    because restarts kept coming soon after each start.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: HostRestartReason
    detail: str
    requested_at: float
    exit_status: int | None = None
    stopped_restarting_at: float | None = None
    restarts: int | None = None
    restarted_process: StoredProcessIdentity | None = None


def host_end_detail(exit_status: int) -> str:
    """How a process ended, from its exit status as ``subprocess`` reports it."""

    if exit_status < 0:
        return f"killed by {signal.Signals(-exit_status).name}"
    return f"exited with status {exit_status}"


def host_restart_text(restart: HostRestart) -> str:
    """The record as a sentence for the person running the Host."""

    reason = _REASON_TEXT[restart.reason]
    if restart.reason is HostRestartReason.HOST_ENDED:
        reason = f"{reason} ({restart.detail})"
    if restart.stopped_restarting_at is None:
        return f"The Host restarted itself at {_clock(restart.requested_at)} because {reason}."
    return (
        f"perdura start stopped restarting the Host at "
        f"{_clock(restart.stopped_restarting_at)} after {restart.restarts} restarts "
        f"that each came soon after a start; the last because {reason}."
    )


def _clock(at: float) -> str:
    return datetime.fromtimestamp(at).isoformat(timespec="seconds")


def host_restart_path(instance_root: Path) -> Path:
    """The record sits beside the Instance lock, outside the audited root."""

    resolved_root = instance_root.expanduser().resolve(strict=False)
    return resolved_root.parent / f"{resolved_root.name}.restart.json"


def record_host_restart(instance_root: Path, restart: HostRestart) -> None:
    write_bytes(
        host_restart_path(instance_root),
        restart.model_dump_json().encode("utf-8"),
        permissions=0o600,
        mode=PublicationMode.REPLACE,
    )


def read_host_restart(instance_root: Path) -> HostRestart | None:
    """The last record, or None when no Host was ever started again."""

    try:
        text = host_restart_path(instance_root).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return HostRestart.model_validate_json(text)


def record_stopped_restarting(
    instance_root: Path, *, restarts: int, at: float
) -> HostRestart | None:
    """Add to the last record that supervision stopped; None when there is none."""

    last = read_host_restart(instance_root)
    if last is None:
        return None
    stopped = last.model_copy(
        update={"stopped_restarting_at": at, "restarts": restarts}
    )
    record_host_restart(instance_root, stopped)
    return stopped


def adopt_host_restart(
    instance_root: Path, process: ProcessIdentity, *, restarted: bool
) -> HostRestart | None:
    """Name ``process`` as the Host the record is now about, and return it.

    A restarted Host takes the record its restart answers. A Host started
    afresh takes only a record of supervision that stopped, so the first Host
    after that stop states it once.
    """

    restart = read_host_restart(instance_root)
    if restart is None or restart.restarted_process is not None:
        return None
    if not restarted and restart.stopped_restarting_at is None:
        return None
    adopted = restart.model_copy(update={"restarted_process": process})
    record_host_restart(instance_root, adopted)
    return adopted


def host_restart_of(
    instance_root: Path, process: ProcessIdentity | None
) -> HostRestart | None:
    """The record ``process`` was started under, or None when it was not."""

    restart = read_host_restart(instance_root)
    if restart is None or process is None:
        return None
    restarted = restart.restarted_process
    if restarted is None or same_process(restarted, process) is not True:
        return None
    return restart


def unanswered_stop(instance_root: Path) -> HostRestart | None:
    """A recorded stop of supervision that no later Host has stated yet."""

    restart = read_host_restart(instance_root)
    if (
        restart is None
        or restart.stopped_restarting_at is None
        or restart.restarted_process is not None
    ):
        return None
    return restart


__all__ = [
    "HOST_RESTART_EXIT_STATUS",
    "HostRestart",
    "HostRestartReason",
    "adopt_host_restart",
    "host_end_detail",
    "host_restart_of",
    "host_restart_path",
    "host_restart_text",
    "read_host_restart",
    "record_host_restart",
    "record_stopped_restarting",
    "unanswered_stop",
]
