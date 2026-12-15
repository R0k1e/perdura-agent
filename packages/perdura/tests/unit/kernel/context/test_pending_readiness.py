"""Pending readiness can be skipped only with complete result-read evidence."""

from __future__ import annotations

import pytest
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    state_with_active_step,
    tool_operation,
)
from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import (
    ContextGoalIdentity,
    HandleReady,
    WebRequestIdentity,
)
from perdura.kernel.context.execution_input import (
    prove_read_readiness,
    settled_goal_holds_all_pending_input,
)
from perdura.kernel.context.goal import ContextGoalReturned
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_SCHEMA_VERSION,
)
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)


@pytest.mark.anyio
@pytest.mark.parametrize("historical_result", [True, False])
async def test_readiness_needs_positive_read_proof_for_each_notification(
    historical_result: bool,
) -> None:
    messages = (MessageId("known"), MessageId("historical"))
    operations = (OperationId("read-now"), OperationId("read-earlier"))
    frames = []
    for message_id, operation_id in zip(messages, operations, strict=True):
        payload = HandleReady(
            operation_id=operation_id,
            context_id=CONTEXT_ID,
            owner_run_id=RUN_ID,
            identity=WebRequestIdentity(
                request_id=str(operation_id), method="GET", url="https://example.test"
            ),
            operation="web.request",
            status=OperationOutcome.SUCCEEDED,
        )
        frames.append(
            RunInboxFrame(
                message_id=message_id,
                schema_version=HANDLE_READY_SCHEMA_VERSION,
                meta=MessageMeta(
                    id=message_id,
                    name=HANDLE_READY,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test:result-read"),
                    ),
                    at=OccurredAt(5),
                ),
                payload=payload.model_dump(mode="json"),
            )
        )
    deliveries = tuple(
        RunInboxDelivery(
            message_id=message_id, run_id=RUN_ID, position=LogPosition(position)
        )
        for position, message_id in enumerate(messages, 1)
    )
    current_proof = tool_operation(
        operation_id="current-result-read",
        tool_name=OperationOperation.RESULT_READ.value,
        arguments={"operation_id": operations[0]},
        result_value={"value": 1},
    )
    historical_proof = tool_operation(
        operation_id="historical-result-read",
        tool_name=OperationOperation.RESULT_READ.value,
        arguments={"operation_id": operations[1]},
        result_value={"value": 2} if historical_result else None,
    )
    state = (
        state_with_active_step()
        .model_copy(
            update={
                "inbox": RunInboxState(frames=tuple(frames), deliveries=deliveries),
                "operations": NativeOperationState(operations=(current_proof,)),
            }
        )
        .current_view()
    )

    async def read_evidence(
        context_id: ContextId,
        through: LogPosition,
        operation_ids: frozenset[OperationId],
    ) -> NativeOperationState:
        assert context_id == CONTEXT_ID and through == state.log_position
        assert operation_ids == frozenset({operations[1]})
        return NativeOperationState(operations=(historical_proof,))

    async def no_children(context_id, through, operation_ids):
        pytest.fail("Ordinary readiness needs no creator Operation")

    result = await prove_read_readiness(state, read_evidence, no_children)
    if historical_result:
        assert result is not None and result.already_read == frozenset(messages)
    else:
        assert result is None
    assert state.inbox.deliveries == deliveries

    reopened = HandleReady.model_validate(frames[1].payload).model_copy(
        update={"identity": ContextGoalIdentity(context_id=CONTEXT_ID)}
    )
    reopened_frame = frames[1].model_copy(
        update={"payload": reopened.model_dump(mode="json")}
    )
    restated_state = state.model_copy(
        update={
            "inbox": RunInboxState(
                frames=(frames[0], reopened_frame), deliveries=deliveries
            )
        }
    )

    async def missing_child(context_id, through, operation_ids):
        assert operation_ids == frozenset({operations[1]})
        return NativeOperationState()

    assert (
        await prove_read_readiness(restated_state, read_evidence, missing_child) is None
    )

    async def read_child(context_id, through, operation_ids):
        assert operation_ids == frozenset({operations[1]})
        return NativeOperationState(
            operations=(
                historical_proof.model_copy(update={"operation_id": operations[1]}),
            )
        )

    scoped = await prove_read_readiness(restated_state, read_evidence, read_child)
    assert scoped is not None and scoped.already_read == frozenset({messages[0]})
    assert scoped.operations.get(operations[1]) is not None


@pytest.mark.parametrize("reopening", [False, True])
def test_settled_goal_can_skip_only_non_reopening_input(reopening: bool) -> None:
    state = state_with_active_step()
    message_id = MessageId("pending")
    frame = RunInboxFrame(
        message_id=message_id,
        schema_version=1,
        meta=MessageMeta(
            id=message_id,
            name=MESSAGE_POSTED if reopening else HANDLE_READY,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:settled-goal"),
            ),
            at=OccurredAt(5),
        ),
        payload={},
    )
    outcome = ContextGoalReturned(
        message_id=MessageId("outcome"),
        occurred_at=OccurredAt(4),
        execution_id=RUN_ID,
        step_id=state.steps[0].step_id,
    )
    state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={"layer": AgentRole.WORKSPACE, "goal_outcome": outcome}
            ),
            "inbox": RunInboxState(
                frames=(frame,),
                deliveries=(
                    RunInboxDelivery(
                        message_id=message_id, run_id=RUN_ID, position=LogPosition(1)
                    ),
                ),
            ),
        }
    )
    assert settled_goal_holds_all_pending_input(state.current_view()) is not reopening
