"""Which namespace generations a Context still reaches, asked of its rows."""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple

from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    NamespaceChange,
    NamespaceView,
    NamespaceWriter,
    VariableLifetime,
)
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    NAMESPACE,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationCommit,
    NamespaceLineageEntry,
)
from perdura.kernel.execution.observation_deltas import (
    NamespaceDiffKind,
    NamespaceItemDelta,
    variable_deltas_between,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId

NAMESPACE_INTERVAL = 32


class NamespaceSnapshot(NamedTuple):
    claim_id: MessageId
    observation: AgentDataPlaneNamespaceObservation
    lifetimes: tuple[VariableLifetime, ...]
    writers: tuple[NamespaceWriter, ...]


class NamespaceWindow(NamedTuple):
    previous: AgentDataPlaneNamespaceObservation | None
    current: NamespaceSnapshot


def namespace_lifetimes(
    prior: NamespaceView | NamespaceSnapshot | None,
    deltas: tuple[NamespaceItemDelta, ...],
    code_run_id: CodeRunId,
) -> tuple[VariableLifetime, ...]:
    bound = (
        {}
        if prior is None
        else {item.name: item for item in prior.lifetimes if item.removed_by is None}
    )
    for delta in deltas:
        name = delta.public_path
        earlier = bound.get(name)
        if delta.kind is NamespaceDiffKind.ADDED:
            bound[name] = VariableLifetime(name=name, created_by=code_run_id, writes=1)
        elif earlier is not None:
            if delta.kind is NamespaceDiffKind.REMOVED:
                bound[name] = earlier.model_copy(update={"removed_by": code_run_id})
            else:
                bound[name] = earlier.model_copy(update={"writes": earlier.writes + 1})
    return tuple(bound.values())


def _overlay[T](
    earlier: tuple[T, ...],
    changed: tuple[T, ...],
    removed: set[str],
    path: Callable[[T], str],
) -> tuple[T, ...]:
    named = {path(item): item for item in earlier if path(item) not in removed}
    named.update((path(item), item) for item in changed)
    return tuple(named.values())


def namespace_window(
    changes: tuple[tuple[CodeRunId, NamespaceChange], ...],
) -> NamespaceWindow | None:
    """Apply the last checkpoint and its deltas, retaining the adjacent pair."""

    if not changes:
        return None
    previous = None
    current = None
    observation = None
    for code_id, change in changes:
        previous = current
        delta = AgentDataPlaneNamespaceObservation.model_validate(change.changed)
        if change.checkpoint is not None:
            observation = delta
            lifetimes = change.checkpoint
            writers = change.writers
        else:
            removed = set(change.removed)
            if observation is None:
                observation = delta
            else:
                observation = delta.model_copy(
                    update={
                        "variables": _overlay(
                            observation.variables,
                            delta.variables,
                            removed,
                            lambda item: item.public_path,
                        ),
                        "functions": _overlay(
                            observation.functions,
                            delta.functions,
                            removed,
                            lambda item: item.public_path,
                        ),
                        "handles": _overlay(
                            observation.handles,
                            delta.handles,
                            removed,
                            lambda item: item.public_path,
                        ),
                        "flat_handle_container_public_paths": (
                            observation.flat_handle_container_public_paths - removed
                        )
                        | delta.flat_handle_container_public_paths,
                    }
                )
            prior = None if previous is None else previous.observation
            lifetimes = namespace_lifetimes(
                previous, variable_deltas_between(observation, prior), code_id
            )
            writers = (
                *(previous.writers if previous is not None else ()),
                *change.writers,
            )
        current = NamespaceSnapshot(
            claim_id=change.claim_id,
            observation=observation,
            lifetimes=lifetimes,
            writers=writers,
        )
    if current is None:
        raise ValueError("Empty namespace history")
    return NamespaceWindow(None if previous is None else previous.observation, current)


def namespace_lineage(rows: RowReader, keep: int) -> tuple[NamespaceLineageEntry, ...]:
    """The head and the generations it replaced, newest first, at most `keep`.

    Every link is the head a CodeRun's commit replaced, so the order is the
    order in which the Context's code committed. It reads one settlement for
    each link and nothing of the rest.
    """

    if keep < 1:
        raise ValueError("Namespace generation retention must keep at least one")
    current = rows.get(NAMESPACE, "singleton")
    lineage: list[NamespaceLineageEntry] = []
    while current is not None:
        lineage.append(current)
        if len(lineage) == keep:
            break
        committed = _commit_of(rows, current)
        if committed is None or committed.generation != current.generation:
            raise ValueError("CodeRun namespace lineage has no matching settlement")
        current = committed.predecessor
    return tuple(lineage)


def _commit_of(
    rows: RowReader, entry: NamespaceLineageEntry
) -> NamespaceGenerationCommit | None:
    for record in rows.where(CODE_RUN_RECORD, "claim", str(entry.code_run_claim_id)):
        settlement = rows.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))
        if settlement is not None:
            return settlement.namespace_commit
    return None


__all__ = ["namespace_lineage"]
