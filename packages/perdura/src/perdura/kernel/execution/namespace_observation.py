"""What a Step's namespace looked like, as the Agent is shown it.

Split from `kernel/task/models.py` when that module passed the kernel size
budget: these four models answer one question -- what the public namespace held
after a Step ran, and which of its Handles the Agent may still reach -- while
what stayed behind answers a different one, about a Task's identity, its
errors and how a Step ends. `StepExecutionRecord` carries an instance of the
last of these, so the dependency runs one way and the seam holds.
"""

from __future__ import annotations

from typing import Annotated, Self

from perdura.abi.notice.agent_context import (
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.tool.handle_status import ReferenceState, ResultState, SessionState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator


class StepNamespaceChangeCounts(BaseModel):
    """Per-class Variable/Function/Handle changes recorded at commit time.

    Computed by the committing executor from what this Step published against
    what it was shown, the same two observations and the same comparison as the
    Step's listed changes, so each count is the number of rows that class lists:
    added, changed and removed alike. The first Step of a Task counts against an
    empty predecessor, so every recorded instance states real counts; there is
    no null member here for "unknown" -- that state is carried by
    ``StepExecutionRecord.namespace_change_counts`` being absent instead.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    variables: Annotated[int, Field(ge=0)]
    functions: Annotated[int, Field(ge=0)]
    handles: Annotated[int, Field(ge=0)]


class StepNamespaceHandleState(BaseModel):
    """Message-safe representation of one post-execution Handle state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    identity: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="task.step_namespace_observation.identity"),
    ]
    reference: ReferenceState
    session: SessionState | None = None
    result: ResultState | None = None
    summary: str
    details: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="task.step_namespace_observation.details"),
    ]

    @field_validator("identity", "details")
    @classmethod
    def _require_json_objects(cls, value: JsonValue) -> JsonValue:
        if not isinstance(value, dict):
            raise ValueError("StepNamespaceHandleState: expected a JSON object")
        return value


class StepNamespaceHandleObservation(BaseModel):
    """One bounded Handle observation carried by a settled Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str
    handle_type: str
    lifecycle_kind: HandleLifecycleKind
    state: StepNamespaceHandleState

    @classmethod
    def from_agent_observation(
        cls,
        observation: AgentDataPlaneHandleObservation,
    ) -> Self:
        state = observation.state
        return cls(
            public_path=observation.public_path,
            handle_type=observation.handle_type,
            lifecycle_kind=observation.lifecycle_kind,
            state=StepNamespaceHandleState(
                kind=state.kind,
                identity=state.identity,
                reference=state.reference,
                session=state.session,
                result=state.result,
                summary=state.summary,
                details=state.details,
            ),
        )

    def to_agent_observation(self) -> AgentDataPlaneHandleObservation:
        if not isinstance(self.state.identity, dict) or not isinstance(
            self.state.details, dict
        ):
            raise ValueError(
                "StepNamespaceHandleObservation: persisted Handle state must carry "
                "JSON object identity and details"
            )
        return AgentDataPlaneHandleObservation(
            public_path=self.public_path,
            handle_type=self.handle_type,
            lifecycle_kind=self.lifecycle_kind,
            state=HandleStateResult(
                kind=self.state.kind,
                identity=self.state.identity,
                reference=self.state.reference,
                session=self.state.session,
                result=self.state.result,
                summary=self.state.summary,
                details=self.state.details,
            ),
        )


class StepNamespaceObservation(BaseModel):
    """Bounded post-execution namespace observation safe for Job Messages."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    functions: tuple[AgentDataPlaneFunction, ...]
    handles: tuple[StepNamespaceHandleObservation, ...]
    variables: tuple[AgentDataPlaneVariable, ...]
    variable_memory_total_bytes: int = Field(ge=0)
    read_public_paths: tuple[str, ...] = ()

    @classmethod
    def from_agent_observation(
        cls,
        observation: AgentDataPlaneNamespaceObservation,
    ) -> Self:
        return cls(
            functions=observation.functions,
            handles=tuple(
                StepNamespaceHandleObservation.from_agent_observation(handle)
                for handle in observation.handles
            ),
            variables=observation.variables,
            variable_memory_total_bytes=observation.variable_memory_total_bytes,
            read_public_paths=observation.read_public_paths,
        )

    def to_agent_observation(self) -> AgentDataPlaneNamespaceObservation:
        return AgentDataPlaneNamespaceObservation(
            functions=self.functions,
            handles=tuple(handle.to_agent_observation() for handle in self.handles),
            variables=self.variables,
            variable_memory_total_bytes=self.variable_memory_total_bytes,
            read_public_paths=self.read_public_paths,
        )


__all__ = [
    "StepNamespaceChangeCounts",
    "StepNamespaceHandleObservation",
    "StepNamespaceHandleState",
    "StepNamespaceObservation",
]
