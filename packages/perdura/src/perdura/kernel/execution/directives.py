"""Closed process-local directives crossing the ContextActor and PythonRuntimeActor boundary."""

from __future__ import annotations

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationRef,
    NamespaceLineageEntry,
)
from perdura.kernel.run.models import RunRecord
from pydantic import BaseModel, ConfigDict


class RunRebindAuthority(BaseModel):
    """Current construction inputs binding one native Run residency.

    `runtime_projection.same_runtime_binding` compares these inputs while
    excluding the Run's evolving execution history. Start-only retention
    inputs are added by `RunActivation` from the newest canonical state.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run: RunRecord
    attempt: AttemptOrdinal
    settings: ExecutionSettings
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    file_policy: CurrentFilePolicy


class RunActivation(RunRebindAuthority):
    """Complete committed input for constructing one volatile Run attempt.

    The fields below are consumed only while a child starts, by
    `perdura.infra.runtime.execution.python_runtime_factory`: the generation
    references decide which directories `remove_orphans` deletes and the media
    digests decide which artifacts are pruned. They are derived in the
    child-start path from the newest committed state rather than carried by a
    supervision pass.
    """

    owned_generation_references: tuple[NamespaceGenerationRef, ...] = ()
    # The Context lineage's retained generations, head first: what the first
    # Step restores, whichever Run owns each.
    recovery_generations: tuple[NamespaceLineageEntry, ...] = ()
    referenced_media_digests: frozenset[str] = frozenset()


__all__ = [
    "RunActivation",
    "RunRebindAuthority",
]
