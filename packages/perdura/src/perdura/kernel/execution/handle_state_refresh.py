"""The per-Step resolution of a Step's observed Handles.

Before a Step's prompt is assembled, every Handle the sandbox observed is asked
of the authority that holds its object, and the answer replaces the states the
Handle carried. One function asks one port; the authorities that answer are
composed behind that port, so the function names no Handle type.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.syscall import OperationState
from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleObservation,
    AgentDataPlaneHandleOperation,
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.plugin.ownership import ContributionOwnerChain
from perdura.abi.tool.async_result import result_state_for_operation_outcome
from perdura.abi.tool.handle import project_handle_details
from perdura.abi.tool.handle_status import (
    HandleStates,
    ReferenceState,
    SessionState,
    handle_state_summary,
)
from perdura.kernel.context.observation import ContextObservationMessages
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.handle_authorities import (
    CONTEXT_HANDLE_TYPE,
    DurableControlAuthority,
    ResourceAuthorityIndex,
)
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
)
from perdura.kernel.execution.handle_registry import (
    HandleClassRegistry,
    handle_spec_for_class,
)
from perdura.kernel.execution.namespace_generation import HandleStateAssignment
from perdura.kernel.operation.handle_state import operation_handle_state
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, RunId
from pydantic import BaseModel, ConfigDict


class HandleStateQuestion(BaseModel):
    """One observed Handle, asked of the authority that holds its object."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handle_type: str
    identity: JsonObject
    reported: HandleStates
    step_started_at: OccurredAt
    holding_run_id: RunId | None


class HandleStateAnswer(BaseModel):
    """What one authority says of a Handle's object at one Step's start."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    states: HandleStates
    operation: AgentDataPlaneHandleOperation | None = None
    details: JsonObject | None = None
    data: JsonObject | None = None


class HandleStateSource(Protocol):
    """Answer for one Handle type and identity, or give no answer.

    The one port the per-Step refresh asks. An implementation composes the
    authorities that can answer; one more is added behind this port and
    nowhere else.
    """

    async def resolve(self, question: HandleStateQuestion) -> HandleStateAnswer | None:
        """Return the authority's answer, or ``None`` when none answers."""
        ...


@dataclass(frozen=True)
class OperationRecordStateSource:
    """The Job's Operation record answers for a Handle that names one.

    An ``operation_id`` the Job does not record is a reference that is gone,
    as recovery resolves it.
    """

    operations: OperationState

    async def resolve(self, question: HandleStateQuestion) -> HandleStateAnswer | None:
        raw_id = question.identity.get("operation_id")
        if not isinstance(raw_id, str) or not raw_id:
            return None
        record = self.operations.get(OperationId(raw_id))
        if record is None:
            return HandleStateAnswer(
                states=question.reported.model_copy(
                    update={"reference": ReferenceState.GONE}
                )
            )
        return HandleStateAnswer(
            states=HandleStates(
                reference=ReferenceState.PRESENT,
                session=question.reported.session,
                result=result_state_for_operation_outcome(record.outcome),
            ),
            operation=operation_handle_state(
                self.operations, record, observed_at=question.step_started_at
            ),
        )


@dataclass(frozen=True)
class DurableControlStateSource:
    """The Job-state authority registered for a Handle type answers for it."""

    authorities: Mapping[str, DurableControlAuthority]
    handle_classes: HandleClassRegistry | None = None

    async def resolve(self, question: HandleStateQuestion) -> HandleStateAnswer | None:
        authority = self.authorities.get(question.handle_type)
        if authority is None:
            return None
        observed = await authority.observe(question.identity)
        if observed is None:
            return HandleStateAnswer(
                states=question.reported.model_copy(
                    update={"reference": ReferenceState.GONE}
                )
            )
        if not observed.refresh_details or self.handle_classes is None:
            return HandleStateAnswer(states=observed.states)
        spec = handle_spec_for_class(self.handle_classes.resolve(question.handle_type))
        return HandleStateAnswer(
            states=observed.states,
            details=project_handle_details(spec, question.identity, observed.data),
            data=observed.data,
        )


@dataclass(frozen=True)
class DriverTableStateSource:
    """The driver that holds a Handle's object says whether it still holds it.

    The answer is a read of the driver's own table. A session the driver still
    holds is open, unless the sandbox already reported it closed. A session
    the driver no longer holds is what that table recorded: closed when its
    owner ended it, crashed when it died without a close record. A driver that
    is not bound on the Task's chain gives no answer, so nothing is turned
    into gone because nobody was asked.
    """

    index: ResourceAuthorityIndex
    chain: ContributionOwnerChain
    context_id: ContextId

    async def resolve(self, question: HandleStateQuestion) -> HandleStateAnswer | None:
        driver = self.index.resolve_held_object_authority(
            question.handle_type, chain=self.chain
        )
        if driver is None:
            return None
        held = driver.holds(question.identity, context_id=self.context_id)
        reported = question.reported
        if reported.session is None:
            return HandleStateAnswer(
                states=reported.model_copy(
                    update={
                        "reference": (
                            ReferenceState.PRESENT if held else ReferenceState.GONE
                        )
                    }
                )
            )
        if reported.session is SessionState.CLOSED:
            session = SessionState.CLOSED
        elif held:
            session = SessionState.OPEN
        else:
            recorded = driver.recorded_end(
                question.identity, context_id=self.context_id
            )
            session = recorded if recorded is not None else SessionState.CRASHED
        return HandleStateAnswer(
            states=reported.model_copy(
                update={"reference": ReferenceState.PRESENT, "session": session}
            )
        )


@dataclass(frozen=True)
class FirstAnswerHandleStateSource:
    """Ask each source in order and return the first answer."""

    sources: tuple[HandleStateSource, ...]

    async def resolve(self, question: HandleStateQuestion) -> HandleStateAnswer | None:
        for source in self.sources:
            answer = await source.resolve(question)
            if answer is not None:
                return answer
        return None


class HandleStateRefresh(BaseModel):
    """One Step's observation as its authorities state it.

    ``assignments`` holds the states of each Handle whose resolved states
    differ from what the sandbox reported, once per type and identity. It is
    empty when the sandbox already holds every resolved state.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    observation: AgentDataPlaneNamespaceObservation
    assignments: tuple[HandleStateAssignment, ...] = ()


def _resolved_states(reported: HandleStates, answered: HandleStates) -> HandleStates:
    """The answer, for exactly the capabilities the observed Handle carries."""

    return HandleStates(
        reference=answered.reference,
        session=(
            reported.session
            if reported.session is None or answered.session is None
            else answered.session
        ),
        result=(
            reported.result
            if reported.result is None or answered.result is None
            else answered.result
        ),
    )


async def refresh_handle_observations(
    observation: AgentDataPlaneNamespaceObservation,
    source: HandleStateSource,
    *,
    step_started_at: OccurredAt,
    holding_run_id: RunId | None,
) -> HandleStateRefresh:
    """Replace every observed Handle's states with its authority's answer.

    The one resolution of a Step's Handles. A Handle no authority answers for
    keeps what the sandbox reported. A capability the observed Handle does not
    carry is never given a state, and the summary is the shared text of the
    resolved states, so the result equals what the sandbox reports once it
    applied ``assignments``.
    """

    refreshed: list[AgentDataPlaneHandleObservation] = []
    assignments: dict[str, HandleStateAssignment] = {}
    for handle in observation.handles:
        reported = handle.state.states()
        answer = await source.resolve(
            HandleStateQuestion(
                handle_type=handle.handle_type,
                identity=handle.state.identity,
                reported=reported,
                step_started_at=step_started_at,
                holding_run_id=holding_run_id,
            )
        )
        if answer is None:
            refreshed.append(handle)
            continue
        states = _resolved_states(reported, answer.states)
        refreshed.append(
            handle.model_copy(
                update={
                    "state": handle.state.model_copy(
                        update={
                            "details": handle.state.details
                            if answer.details is None
                            else answer.details,
                            "reference": states.reference,
                            "session": states.session,
                            "result": states.result,
                            "summary": handle_state_summary(handle.state.kind, states),
                        }
                    ),
                    "operation": answer.operation,
                }
            )
        )
        if states != reported or answer.details is not None:
            assignment = HandleStateAssignment(
                handle_type=handle.handle_type,
                identity=handle.state.identity,
                states=states,
                details=answer.data,
            )
            assignments.setdefault(
                json.dumps(
                    [assignment.handle_type, assignment.identity], sort_keys=True
                ),
                assignment,
            )
    return HandleStateRefresh(
        observation=observation.model_copy(update={"handles": tuple(refreshed)}),
        assignments=tuple(assignments.values()),
    )


@dataclass(frozen=True)
class _OneSnapshot:
    """One Context's committed state, as an inference reads it."""

    state: ContextState

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id:
            raise ValueError("A snapshot answers only for its own Context")
        return self.state


async def handles_as_now(
    observation: AgentDataPlaneNamespaceObservation,
    state: ContextState,
    *,
    handle_classes: HandleClassRegistry,
    messages: ContextObservationMessages,
    observed_at: OccurredAt,
    holding_run_id: RunId | None,
) -> AgentDataPlaneNamespaceObservation:
    """The namespace a settlement observed, its Handles as this snapshot has them.

    Code observes its Handles when it settles, and what they hold goes on
    changing in the Context: a timer fires, a WorkItem ends, an Operation
    settles. Each Handle whose object this Context's state holds reads it
    from the snapshot; an Agent Handle reads another Context and keeps what
    code observed.
    """

    authorities = context_state_durable_control_authorities(
        _OneSnapshot(state), state.record.context_id, messages=messages
    )
    del authorities[CONTEXT_HANDLE_TYPE]
    refreshed = await refresh_handle_observations(
        observation,
        FirstAnswerHandleStateSource(
            sources=(
                OperationRecordStateSource(operations=state.operations),
                DurableControlStateSource(
                    authorities=authorities, handle_classes=handle_classes
                ),
            )
        ),
        step_started_at=observed_at,
        holding_run_id=holding_run_id,
    )
    return refreshed.observation
