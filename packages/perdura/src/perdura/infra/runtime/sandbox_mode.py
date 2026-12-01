"""Which sandbox mode the running Host resolved, readable while it runs.

A Host that cannot construct the OS sandbox still starts: Tasks run without it,
and Perdura's own write-scope checks remain. Whoever reads a run's results needs to
know which of the two it got. The Host records its resolved mode beside the
Instance lock, stamped with the lock holder's runtime identity, and a reader
reports it only while that same holder is the live one, so a record left by an
earlier Host is never mistaken for the current mode.
"""

from __future__ import annotations

import os
from pathlib import Path

from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.primitive.durable_io import sync_directory, sync_file
from pydantic import BaseModel, ConfigDict


class HostSandboxMode(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    runtime_id: str
    active: bool
    backend: str
    reason: str | None = None


def host_sandbox_mode(
    boundary: ResolvedProcessBoundary, *, runtime_id: str
) -> HostSandboxMode:
    degradation = boundary.degradation
    active = (
        degradation is None
        and not boundary.isolation_released
        and boundary.kind is not ProcessBoundaryKind.MANAGED_PROCESS
    )
    return HostSandboxMode(
        runtime_id=runtime_id,
        active=active,
        backend=boundary.kind.value,
        reason=(
            None
            if degradation is None
            else f"{degradation.code.value}: {degradation.detail}"
        ),
    )


def host_sandbox_mode_path(instance_root: Path) -> Path:
    """The record sits beside the Instance lock, outside the audited root."""

    resolved_root = instance_root.expanduser().resolve(strict=False)
    return resolved_root.parent / f"{resolved_root.name}.sandbox.json"


def record_host_sandbox_mode(instance_root: Path, mode: HostSandboxMode) -> None:
    path = host_sandbox_mode_path(instance_root)
    pending = path.with_name(f"{path.name}.{os.getpid()}.pending")
    with pending.open("w", encoding="utf-8") as stream:
        stream.write(mode.model_dump_json())
        stream.flush()
        sync_file(stream)
    os.replace(pending, path)
    sync_directory(path.parent)


def read_host_sandbox_mode(
    instance_root: Path, *, runtime_id: str
) -> HostSandboxMode | None:
    """The live Host's mode, or None when the record is absent or not its own."""

    try:
        text = host_sandbox_mode_path(instance_root).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    mode = HostSandboxMode.model_validate_json(text)
    return mode if mode.runtime_id == runtime_id else None


__all__ = [
    "HostSandboxMode",
    "host_sandbox_mode",
    "host_sandbox_mode_path",
    "read_host_sandbox_mode",
    "record_host_sandbox_mode",
]
