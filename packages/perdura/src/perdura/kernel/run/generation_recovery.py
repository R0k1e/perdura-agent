"""Select the namespace generations a Context's lineage still reaches."""

from __future__ import annotations

from typing import TYPE_CHECKING

from anyio import to_thread
from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleRecovery,
    AgentHandleRecoveryOutcome,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationAvailability,
    NamespaceGenerationPayload,
    NamespaceGenerationRead,
    NamespaceGenerationRef,
    NamespaceGenerationStore,
    NamespaceLineageEntry,
)
from perdura.kernel.legacy import steps as legacy_steps
from perdura.primitive.identities import ContextId, RunId

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


async def read_latest_namespace_generation(
    store: NamespaceGenerationStore,
    context_id: ContextId,
    lineage: tuple[NamespaceLineageEntry, ...],
) -> NamespaceGenerationRead | None:
    """Read a committed generation, falling back through its Context lineage."""
    for entry in lineage:
        generation = await to_thread.run_sync(
            store.read, context_id, entry.owner, (entry.generation,)
        )
        if generation is not None:
            return generation
    return None


def namespace_restore_notes(
    lineage: tuple[NamespaceLineageEntry, ...],
    stored: NamespaceGenerationRead | None,
    generation: NamespaceGenerationPayload | None,
    handles: tuple[AgentDataPlaneHandleRecovery, ...] = (),
) -> tuple[str, ...]:
    """What the first code on a restored namespace is told it does not have.

    Nothing is said when the newest commit was restored whole. The notes name
    what is missing and never say why the namespace was restored.
    """

    if not lineage:
        return ()
    if stored is None or generation is None:
        return (
            "No saved namespace could be read, so the namespace is empty: the "
            "names earlier code bound are gone.",
        )
    notes: list[str] = []
    if stored.reference != lineage[0].generation:
        notes.append(
            "The newest saved namespace could not be read, so the names are as "
            "the code before it left them; the later changes are gone."
        )
    if generation.availability is NamespaceGenerationAvailability.UNAVAILABLE:
        reason = (
            "its values could not be saved"
            if generation.unavailable is None
            else generation.unavailable.summary
        )
        names = ", ".join(
            variable.public_path for variable in generation.observation.variables
        )
        notes.append(
            f"The saved values could not be restored ({reason})"
            + (f"; names not restored: {names}." if names else ".")
        )
    else:
        omitted = tuple(
            variable.public_path
            for variable in generation.observation.variables
            if variable.checkpoint_omission is not None
        )
        if omitted:
            notes.append(
                "Names not restored, because their values could not be saved: "
                f"{', '.join(omitted)}."
            )
    notes.extend(
        f"{entry.public_path} ({entry.handle_type}): {entry.detail}"
        for entry in handles
        if entry.outcome is not AgentHandleRecoveryOutcome.RECONCILED
    )
    return tuple(notes)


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
            predecessor = legacy_steps.step_by_id(
                state, current.step_id
            ).namespace_predecessor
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
    for step in reversed(legacy_steps.steps_of(state, run_id)):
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
