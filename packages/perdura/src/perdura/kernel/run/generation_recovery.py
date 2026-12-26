"""Select the namespace generations a Context's lineage still reaches."""

from __future__ import annotations

from anyio import to_thread
from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleRecovery,
    AgentHandleRecoveryOutcome,
)
from perdura.kernel.execution.namespace_generation import (
    NOTHING_LOST,
    NamespaceGenerationAvailability,
    NamespaceGenerationPayload,
    NamespaceGenerationRead,
    NamespaceGenerationStore,
    NamespaceLineageEntry,
    NamespaceRestoreLosses,
)
from perdura.primitive.identities import ContextId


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
    *,
    losses: NamespaceRestoreLosses = NOTHING_LOST,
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
    if losses.unreadable:
        observed_types = {
            variable.public_path: variable.value_type
            for variable in generation.observation.variables
        } | {
            function.public_path: "function"
            for function in generation.observation.functions
        }
        for name in sorted(losses.unreadable):
            value_type = observed_types.get(name)
            kind = f" ({value_type})" if value_type else ""
            notes.append(
                f"{name}{kind}: could not be restored ({losses.unreadable[name]}), "
                "so its name was not restored."
            )
    for part, names in sorted(losses.missing_parts.items()):
        saved = f" It was saved in {', '.join(names)}." if names else ""
        notes.append(
            f"{part} is not available now.{saved} The names are restored, "
            f"and using {part} raises an error until it is available again."
        )
    return tuple(notes)
