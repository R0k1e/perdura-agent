"""Which Contexts of an Instance cannot open, read from its stores alone.

Nothing is opened for writing and no lock is taken, so it can be asked while a
Host holds the Instance. A Context that fails only once its owner reads more
than its store's format and its own record is known to the Host alone.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.generation_gate import InstanceStoreInspection
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.schema import readonly_uri
from perdura.kernel.instance.context_provisioning import (
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, ConfigDict


class UnavailableContexts(BaseModel):
    """How many Agents of an Instance cannot open; at least one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    personal: bool = False
    workspaces: int = 0
    all_workspaces: int = 0
    other_agents: int = 0
    # A running Host upgrades every store before it serves, so one still in an
    # earlier format is one it could not upgrade.
    not_upgraded: bool = False

    @property
    def sentence(self) -> str:
        parts = ["Personal"] if self.personal else []
        if self.workspaces:
            parts.append(f"{self.workspaces} of {self.all_workspaces} workspaces")
        if self.other_agents:
            agents = "Agent" if self.other_agents == 1 else "Agents"
            other = "other " if parts or self.all_workspaces else ""
            parts.append(f"{self.other_agents} {other}{agents}")
        return f"{' and '.join(parts)} cannot open"


def unavailable_contexts(
    inspection: InstanceStoreInspection, *, host_serves: bool
) -> UnavailableContexts | None:
    """Count what cannot open; ``None`` when every Context has a sound store."""

    if not inspection.instance_log_exists:
        return None
    root = inspection.instance_root
    damaged = {root / item.relative_path for item in inspection.diagnostics}
    if plan_message_log_generation(inspection.instance_log_path).steps:
        # An earlier release's directory is read by the upgrade alone.
        return UnavailableContexts(other_agents=len(damaged)) if damaged else None
    not_upgraded = {
        store
        for store in (root / "domain.db" for root in inspection.context_roots)
        if host_serves and plan_message_log_generation(store).steps
    }
    entries = _entries(inspection.instance_log_path)
    lost = [
        entry.intent.layer
        for entry in entries
        if (store := context_store_path(root, entry.intent.context_id)) in damaged
        or store in not_upgraded
        or not store.is_file()
    ]
    if not lost:
        return None
    layers = Counter(lost)
    return UnavailableContexts(
        personal=layers[AgentRole.PERSONAL] > 0,
        workspaces=layers[AgentRole.WORKSPACE],
        all_workspaces=sum(
            entry.intent.layer is AgentRole.WORKSPACE for entry in entries
        ),
        other_agents=layers[AgentRole.CHILD],
        not_upgraded=bool(not_upgraded),
    )


def _entries(instance_log: Path) -> tuple[ContextDirectoryEntry, ...]:
    with closing(sqlite3.connect(readonly_uri(instance_log), uri=True)) as connection:
        connection.execute("BEGIN")
        rows = InstanceRows.read(
            SQLiteRows(connection, LogPosition(0)), LogPosition(0), host_timezone=None
        )
        return tuple(
            entry
            for entry in rows.contexts.entries
            if entry.phase is ContextProvisioningPhase.READY
        )


__all__ = ["UnavailableContexts", "unavailable_contexts"]
