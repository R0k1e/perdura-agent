"""Immutable live-namespace observation contracts shared with the sandbox.

Kept free of Host prompt-window, subscription-observation, and event-plugin
imports so the resident sandbox process loads only the namespace observation
types it produces and validates.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal

from perdura.abi.deferred_model import DeferredBoundaryModel
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.tool.specification import (
    HandleLifecycleKind,
    HandleStateResult,
)
from perdura.primitive.identities import StepId
from pydantic import (
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
)


def require_ordered_tuple(value: object, *, location: str) -> object:
    if not isinstance(value, tuple):
        raise ValueError(
            f"{location}: expected an ordered tuple; actual_type={type(value).__name__}"
        )
    return value


class AgentDataPlaneFunction(DeferredBoundaryModel):
    """One public function observed from the Task namespace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str
    signature: str
    documentation_summary: str
    is_coroutine: bool
    created_step_id: StepId
    last_modified_step_id: StepId


class AgentDataPlaneHandleOperation(DeferredBoundaryModel):
    """What the Job records of the Operation one observed Handle names.

    ``outcome`` is absent while the Operation has not ended. ``elapsed_seconds``
    runs from the request to the observation clock while it runs and to
    the ending once it ended. ``deadline_seconds`` is the budget the request
    declared, absent when it declared none. ``read`` is whether the observing
    Task has a recorded read of the result that returned the ending.
    ``waits_for_approval`` is said only while a person has not decided.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: OperationOutcome | None = None
    elapsed_seconds: int = Field(ge=0)
    deadline_seconds: int | None = Field(default=None, gt=0)
    read: bool = False
    waits_for_approval: bool = Field(default=False, exclude_if=lambda value: not value)


class AgentDataPlaneHandleObservation(DeferredBoundaryModel):
    """Frozen cross-process observation of one public sandbox Handle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str
    handle_type: str
    lifecycle_kind: HandleLifecycleKind
    state: HandleStateResult
    # Absent on a Handle whose identity names no recorded Operation and on
    # the sandbox observation before Host resolution.
    operation: AgentDataPlaneHandleOperation | None = None


@unique
class CheckpointOmissionKind(StrEnum):
    """Why the last namespace checkpoint could not hold a Variable's value.

    - ``BUFFER_OVER_OBJECT_LIMIT``: one buffer the value reaches is larger
      than the sandbox's file-size limit, the largest object a checkpoint
      can hand over.
    - ``UNSERIALIZABLE``: the value, or something it reaches, cannot be
      pickled -- an open file, a socket, a generator, a lock, some C
      extension objects.
    """

    BUFFER_OVER_OBJECT_LIMIT = "buffer_over_object_limit"
    UNSERIALIZABLE = "unserializable"


class AgentDataPlaneBufferOverLimitOmission(DeferredBoundaryModel):
    """A Variable the last checkpoint omitted for a buffer over the object limit.

    The value is lost if the Task's residency is replaced.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[CheckpointOmissionKind.BUFFER_OVER_OBJECT_LIMIT]
    buffer_bytes: int = Field(ge=1)
    limit_bytes: int = Field(ge=0)


class AgentDataPlaneUnserializableOmission(DeferredBoundaryModel):
    """A Variable the last checkpoint omitted because it cannot be pickled.

    ``error`` is the pickler's exception, ``<type>: <message>``, clipped to
    one bounded line. The value is lost if the Task's residency is replaced.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[CheckpointOmissionKind.UNSERIALIZABLE]
    error: str = Field(min_length=1)


# A Variable whose value the last namespace checkpoint could not hold: the
# checkpoint omitted its top-level name and saved every other name.
AgentDataPlaneCheckpointOmission = Annotated[
    AgentDataPlaneBufferOverLimitOmission | AgentDataPlaneUnserializableOmission,
    Field(discriminator="kind"),
]


class AgentDataPlaneVariable(DeferredBoundaryModel):
    """One bounded public non-handle value observed from the Task namespace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str
    value_type: str
    bounded_value_excerpt: str
    estimated_bytes: int = Field(ge=0)
    # A digest of the whole value, for telling whether it changed where its
    # bounded excerpt cannot. Compared, and never rendered into the prompt.
    # `None` on a Variable this field was not recorded for.
    value_fingerprint: str | None = None
    # The Step whose namespace access last recorded an assignment to this
    # name or an access to a mutable value under it -- the same two
    # conditions the sandbox already marks memory-dirty on
    # (TaskExecutionNamespace._record_variable_write,
    # TaskExecutionNamespace.__getitem__), stamped from the live StepId
    # rather than from `_var_step`, which also advances on an ordinary read
    # of an immutable value and so cannot serve as a change stamp. `None` on
    # a name this run has not yet stamped (PROMPT-TAIL-008).
    last_changed_step_id: StepId | None = None
    # Set when the last namespace checkpoint omitted this name; `None` when it
    # was checkpointed or no checkpoint has been taken.
    checkpoint_omission: AgentDataPlaneCheckpointOmission | None = None


class AgentDataPlaneNamespaceObservation(DeferredBoundaryModel):
    """One exact observation from the live TaskExecutionNamespace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    functions: tuple[AgentDataPlaneFunction, ...]
    handles: tuple[AgentDataPlaneHandleObservation, ...]
    variables: tuple[AgentDataPlaneVariable, ...]
    variable_memory_total_bytes: int = Field(ge=0)
    # Every public variable name the sandbox observed subscripted
    # (`ns[name]`) out of the live namespace since the previous flush,
    # deduplicated. `()` when nothing was read. Read access that bypasses
    # `__getitem__` at the
    # CPython C layer (`dict.get`, `in`) is not observable and is not
    # represented here (TaskExecutionNamespace docstring).
    read_public_paths: tuple[str, ...] = ()
    # Every public name bound to a list, tuple, or dict whose direct
    # elements/values are *all* themselves a Handle, stamped once at
    # observation time from the live value (`is_handle_value` -- a
    # structural, type-level fact, not a lifecycle one).
    # `render_handles_section` reads this to skip
    # per-element `[Handles]` rows for such a container: `[Variables]`'s own
    # `len=N handles types={...}` aggregate already states the same content
    # once, and this display-only convergence never removes an entry from
    # `handles` itself -- disclosure and recovery keep reading that
    # unchanged, complete field. An empty set also serves bounded Step
    # observations, which carry no container aggregation metadata and render
    # every Handle individually.
    flat_handle_container_public_paths: frozenset[str] = frozenset()

    @field_validator(
        "functions", "handles", "variables", "read_public_paths", mode="before"
    )
    @classmethod
    def _require_ordered_observations(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        normalized = tuple(value) if isinstance(value, list) else value
        return require_ordered_tuple(
            normalized,
            location=f"AgentDataPlaneNamespaceObservation.{info.field_name or 'row'}",
        )


__all__ = [
    "AgentDataPlaneBufferOverLimitOmission",
    "AgentDataPlaneCheckpointOmission",
    "AgentDataPlaneFunction",
    "AgentDataPlaneHandleObservation",
    "AgentDataPlaneHandleOperation",
    "AgentDataPlaneNamespaceObservation",
    "AgentDataPlaneUnserializableOmission",
    "AgentDataPlaneVariable",
    "CheckpointOmissionKind",
    "require_ordered_tuple",
]
