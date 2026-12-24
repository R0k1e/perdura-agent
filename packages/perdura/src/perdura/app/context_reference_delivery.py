"""Deliver the content a Context references into its own directory."""

from collections.abc import Callable
from typing import Protocol

from perdura.abi.context_reference import ReferenceRecord, ResolvedReference
from perdura.abi.execution.reference_input import (
    ReferenceInputKind,
    StepReferenceAvailable,
    StepReferenceInput,
    StepReferenceUnavailable,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_export_reads import ContextExportReads
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.rows import REFERENCE
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.primitive.identities import ContextId


class ReferenceMaterializer(Protocol):
    async def __call__(
        self,
        *,
        context_id: ContextId,
        delivery: str,
        reference: ResolvedReference,
        content: bytes,
    ) -> StepReferenceAvailable: ...


def version_delivery(reference: ResolvedReference) -> str:
    """One path per published version: it changes exactly when the content does."""

    exported = reference.export
    return "\x00".join(
        ("version", exported.context_id, exported.export_id, exported.version)
    )


class ContextReferenceDelivery:
    def __init__(
        self,
        *,
        contexts: ContextReads,
        exports: ContextExportReads,
        inputs: ReferenceMaterializer,
    ) -> None:
        self._contexts = contexts
        self._exports = exports
        self._inputs = inputs

    async def deliver_held(
        self, context_id: ContextId, *, delivery: Callable[[ResolvedReference], str]
    ) -> tuple[StepReferenceInput, ...]:
        """Write each reference the Context may read now; name each it may not.

        ``delivery`` identifies the write: content under one identity never
        changes. The caller holds the admission coordinator.
        """

        references = await self._contexts.read(
            context_id, lambda rows: rows.all(REFERENCE)
        )
        return tuple(
            [
                await self._deliver(context_id, reference, delivery)
                for reference in references
            ]
        )

    async def _deliver(
        self,
        context_id: ContextId,
        reference: ReferenceRecord,
        delivery: Callable[[ResolvedReference], str],
    ) -> StepReferenceInput:
        try:
            resolved = await self._exports.resolve_held(reference)
            content = await self._exports.read_held(reference, resolved.export)
        except ContextAccessDenied:
            return self._unavailable(reference, denied=True)
        except (ContextRuntimeUnavailableError, LookupError, ResourceNotRegistered):
            return self._unavailable(reference, denied=False)
        return await self._inputs(
            context_id=context_id,
            delivery=delivery(resolved),
            reference=resolved,
            content=content,
        )

    @staticmethod
    def _unavailable(
        reference: ReferenceRecord, *, denied: bool
    ) -> StepReferenceUnavailable:
        return StepReferenceUnavailable(
            kind=ReferenceInputKind.ACCESS_DENIED
            if denied
            else ReferenceInputKind.UNAVAILABLE,
            reference_id=reference.reference_id,
            source_context_id=reference.source_context_id,
            export_id=reference.export_id,
            label=reference.label,
        )


__all__ = [
    "ContextReferenceDelivery",
    "ReferenceMaterializer",
    "version_delivery",
]
