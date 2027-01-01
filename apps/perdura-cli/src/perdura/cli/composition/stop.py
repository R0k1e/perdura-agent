"""Gracefully stop the supervisor that owns the selected Instance."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import psutil
import typer
from perdura.infra.config.paths import current_instance_selection
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    same_process,
    wait_for_process_identity_exit,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    InstanceLockState,
    instance_lock_path,
)
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS

_SUPERVISOR_PREFIX = "cli-supervisor-"


def _supervisor_lock_path(instance_root: Path) -> Path:
    return instance_lock_path(instance_root).with_suffix(".lock.supervisor")


def supervisor_lock(instance_root: Path) -> InstanceLock:
    """Publish the supervisor's own process identity for its entire lifetime."""
    identity = capture_process_identity(os.getpid())
    if identity is None:
        raise RuntimeError("Perdura could not identify its Host supervisor.")
    path = _supervisor_lock_path(instance_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    return InstanceLock(
        path=path,
        # A supervisor whose Host is stopping is about to end with it.
        stop_record=instance_lock_path(instance_root),
        holder=InstanceLockHolder(
            pid=identity.pid,
            started_at=identity.create_time,
            runtime_id=f"{_SUPERVISOR_PREFIX}{uuid4().hex}",
            process=identity,
        ),
    )


async def stop_supervisor(path: Path, holder: InstanceLockHolder) -> None:
    # A supervisor of an older version published only its start time.
    recorded = holder.process or ProcessIdentity(
        pid=holder.pid, create_time=holder.started_at
    )
    try:
        supervisor = psutil.Process(holder.pid)
    except psutil.NoSuchProcess:
        return
    identity = capture_process_identity(holder.pid)
    if (
        identity is None
        or same_process(recorded, identity) is not True
        or InstanceLock.observe(path).holder != holder
    ):
        raise RuntimeError("Perdura could not confirm the same live Host supervisor.")
    try:
        supervisor.terminate()
    except psutil.NoSuchProcess:
        return
    async with asyncio.timeout(HOST_STOP_DEADLINE_SECONDS):
        await wait_for_process_identity_exit(identity)


def stop_command() -> int:
    """Stop the Host supervisor for this Instance and wait for shutdown."""
    selection = current_instance_selection()
    if selection is None:
        raise RuntimeError("CLI Instance selection is unavailable")
    instance_dir = selection.paths.instance_dir
    path = _supervisor_lock_path(instance_dir)
    owner = InstanceLock.observe(path)
    if owner.state is not InstanceLockState.NOT_HELD:
        holder = owner.holder
        if holder is None or not holder.runtime_id.startswith(_SUPERVISOR_PREFIX):
            typer.echo("Perdura could not verify the Host supervisor.", err=True)
            return 1
        try:
            asyncio.run(stop_supervisor(path, holder))
        except TimeoutError:
            typer.echo(
                "Perdura did not stop within the Host shutdown deadline.", err=True
            )
            return 1
        except (OSError, psutil.Error, RuntimeError) as error:
            typer.echo(f"Perdura could not request a graceful stop: {error}", err=True)
            return 1
    if InstanceLock.observe(path).state is not InstanceLockState.NOT_HELD:
        typer.echo("Perdura still has a Host supervisor for this Instance.", err=True)
        return 1
    if (
        InstanceLock.observe(instance_lock_path(instance_dir)).state
        is not InstanceLockState.NOT_HELD
    ):
        typer.echo(
            "Perdura could not verify that the Instance lock was released. "
            "If the Host was started by an older version, quit it from its original launcher.",
            err=True,
        )
        return 1
    typer.echo("Perdura is stopped.")
    return 0
