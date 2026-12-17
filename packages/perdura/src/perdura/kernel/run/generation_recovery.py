"""Select the namespace generations a Context's lineage still reaches."""

from __future__ import annotations

from typing import TYPE_CHECKING

from anyio import to_thread
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationRead,
    NamespaceGenerationRef,
    NamespaceGenerationStore,
    NamespaceLineageEntry,
)
from perdura.primitive.identities import ContextId, RunId

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


async def read_latest_namespace_generation(
    store: NamespaceGenerationStore,
    context_id: ContextId,
    lineage: tuple[NamespaceLineageEntry, ...],
) -> tuple[NamespaceLineageEntry, NamespaceGenerationRead] | None:
    """Read a committed generation, falling back through its Context lineage."""
    for entry in lineage:
        generation = await to_thread.run_sync(
            store.read, context_id, entry.owner, (entry.generation,)
        )
        if generation is not None:
            return entry, generation
    return None


def namespace_lineage(
    state: ContextState,
    keep: int,
) -> tuple[NamespaceLineageEntry, ...]:
    """The head and the generations it replaced, newest first, at most `keep`.

    The head names the newest generation of its owning Run; every link is the
    head a terminal commit replaced, so the order is execution order across the
    Context's Runs.
    """
    if keep < 1:
        raise ValueError("Namespace generation retention must keep at least one")
    head = state.namespace_head
    if head is None:
        return ()
    if head.run_id is not None and head.generation != _newest_terminal_generation(
        state, head.run_id
    ):
        raise ValueError(
            "Context namespace head must equal its owner's newest terminal generation"
        )
    lineage = [head]
    current = head
    while len(lineage) < keep:
        if current.step_id is not None:
            predecessor = state.step(current.step_id).namespace_predecessor
        else:
            committed = next(
                (
                    item.namespace_commit
                    for item in reversed(state.code_runs.settled)
                    if item.claim.claim_id == current.code_run_claim_id
                ),
                None,
            )
            if committed is None or committed.generation != current.generation:
                raise ValueError("CodeRun namespace lineage has no matching settlement")
            predecessor = committed.predecessor
        if predecessor is None:
            break
        lineage.append(predecessor)
        current = predecessor
    return tuple(lineage)


def retained_generation_references(
    state: ContextState,
    keep: int,
) -> tuple[NamespaceGenerationRef, ...]:
    """The generations among the namespace lineage's newest `keep`.

    The Context's one runtime cache entry keeps exactly what its lineage still
    reaches, whichever Run wrote it.
    """
    return tuple(entry.generation for entry in namespace_lineage(state, keep))


def _newest_terminal_generation(
    state: ContextState, run_id: RunId
) -> NamespaceGenerationRef | None:
    for step in reversed(state.steps_of(run_id)):
        terminal = step.terminal
        if terminal is None or terminal.namespace_manifest_sha256 is None:
            continue
        if step.terminal_message_id is None:
            raise ValueError("Namespace generation requires its terminal Message")
        return NamespaceGenerationRef(
            step_terminal_message_id=step.terminal_message_id,
            manifest_sha256=terminal.namespace_manifest_sha256,
        )
    return None
