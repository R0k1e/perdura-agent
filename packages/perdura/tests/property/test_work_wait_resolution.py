from __future__ import annotations

import string

from helpers.agent_visible_wait_view import agent_visible_binding
from helpers.work_item_grounding import grounding_refs
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.handle_ready import ContextGoalIdentity, HandleReady
from perdura.kernel.context.scheduling.models import ScheduleId, ScheduleState
from perdura.kernel.context.work.decisions import (
    decide_create_work_item,
    decide_start_work_item,
)
from perdura.kernel.context.work.models import (
    CreateWorkItem,
    RegisterWorkWait,
    StartWorkItem,
    WorkItemId,
    WorkPhase,
    WorkResolutionMessage,
    WorkState,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.reducer import (
    reduce_wait_registered,
    reduce_work_created,
    reduce_work_started,
)
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    awaited_handle_wait,
    message_matches,
)
from perdura.kernel.context.work.wait_decisions import decide_register_wait
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
)

_OPERATION_ALPHABET = string.ascii_letters + string.digits + ":-_"


def _handle_ready(operation_id: str) -> WorkResolutionMessage:
    """The canonical readiness fact one settled Handle operation publishes."""

    ready = HandleReady(
        operation_id=OperationId(operation_id),
        context_id=ContextId("context"),
        owner_run_id=RunId("run"),
        identity=ContextGoalIdentity(context_id=ContextId("child-context")),
        operation="agents.result",
        status=OperationOutcome.SUCCEEDED,
    )
    message = Message(
        meta=MessageMeta(
            id=MessageId(f"ready:{operation_id}"),
            name=HANDLE_READY,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("property:handle"),
            ),
            at=OccurredAt(4.0),
        ),
        data=ready,
    )
    return WorkResolutionMessage(
        meta=message.meta,
        data=message.data.model_dump(mode="json"),
    )


@given(due_at=st.floats(min_value=0.0, max_value=1e9, allow_nan=False))
def test_wait_registration_replay_is_deterministic(due_at: float) -> None:
    created = decide_create_work_item(
        CreateWorkItem(
            work_item_id=WorkItemId("work"),
            context_id=ContextId("context"),
            run_id=RunId("run"),
            step_id=StepId("step"),
            goal="goal",
            initial_refs=grounding_refs(),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("created"),
            occurred_at=OccurredAt(1.0),
        ),
        WorkState(),
    )
    ready = reduce_work_created(WorkState(), created)
    started = decide_start_work_item(
        StartWorkItem(
            run_id=RunId("run"),
            step_id=StepId("step"),
            work_item_id=WorkItemId("work"),
            message_id=MessageId("started"),
            occurred_at=OccurredAt(2.0),
        ),
        ready,
    )
    active = reduce_work_started(ready, started)
    registration = decide_register_wait(
        RegisterWorkWait(
            run_id=RunId("run"),
            work_item_id=WorkItemId("work"),
            wait=DeadlineWorkWait(due_at=due_at),
            deadline_schedule_id=ScheduleId("deadline"),
            message_id=MessageId("registration"),
            occurred_at=OccurredAt(3.0),
            schedule_message_id=MessageId("schedule-registered"),
        ),
        active,
        ScheduleState(),
    )

    live = reduce_wait_registered(
        active,
        registration.work_wait_registered,
        registration_id=MessageId("registration"),
    )
    replay = reduce_wait_registered(
        reduce_work_started(reduce_work_created(WorkState(), created), started),
        registration.work_wait_registered,
        registration_id=MessageId("registration"),
    )

    assert live == replay
    item = live.require(WorkItemId("work"))
    assert item.phase is WorkPhase.ACTIVE
    assert item.context_id == ContextId("context")
    assert item.created_by_run_id == RunId("run")
    assert item.created_from_step_id == StepId("step")
    assert item.active_wait is not None
    assert item.active_wait.run_id == RunId("run")
    assert item.active_wait.registration_id == MessageId("registration")
    assert item.active_wait.wait == DeadlineWorkWait(due_at=due_at)


@given(
    awaited=st.text(alphabet=_OPERATION_ALPHABET, min_size=1, max_size=24),
    other=st.text(alphabet=_OPERATION_ALPHABET, min_size=1, max_size=24),
)
def test_an_awaited_handle_wait_selects_exactly_its_own_operation(
    awaited: str,
    other: str,
) -> None:
    """The derived condition is an identity test on one Operation, nothing wider."""

    wait = awaited_handle_wait(((OperationId(awaited), None),))

    assert message_matches(
        wait.matches[0],
        _handle_ready(awaited),
        view=agent_visible_binding,
    )
    assert message_matches(
        wait.matches[0],
        _handle_ready(other),
        view=agent_visible_binding,
    ) == (other == awaited)
