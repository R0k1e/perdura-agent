"""Materialize a legally delivered immutable version through the shared writer."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath

from perdura.abi.context_reference import ResolvedReference
from perdura.abi.execution.reference_input import (
    REFERENCE_INPUTS_DIRECTORY,
    StepReferenceAvailable,
)
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.plugin.artifact_materializer import materialize_confined_file
from perdura.primitive.identities import ContextId, RunId, StepId


@dataclass(frozen=True)
class ContextReferenceInputs:
    instance_root: Path

    async def __call__(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
        reference: ResolvedReference,
        content: bytes,
    ) -> StepReferenceAvailable:
        exported = reference.export
        if reference.reference.owner_context_id != context_id:
            raise ValueError("Reference input belongs to another consuming Context")
        if sha256(content).hexdigest() != exported.content_digest:
            raise ValueError(
                "Reference materialization must retain its exact published bytes"
            )
        relative = (
            PurePosixPath(REFERENCE_INPUTS_DIRECTORY)
            / sha256(str(step_id).encode()).hexdigest()
            / sha256(str(reference.reference.reference_id).encode()).hexdigest()
            / "content"
        )
        root = context_shared_root(self.instance_root, context_id)
        target = root / str(relative)
        if target.exists() and target.read_bytes() != content:
            raise ValueError(
                "A delivered Step input cannot change its immutable content"
            )
        materialize_confined_file(root=root, target=target, content=content)
        return StepReferenceAvailable(
            reference_id=reference.reference.reference_id,
            source_context_id=exported.context_id,
            export_id=exported.export_id,
            version=exported.version,
            resource_id=exported.resource_id,
            content_digest=exported.content_digest,
            label=reference.reference.label,
            relative_path=str(relative),
        )
