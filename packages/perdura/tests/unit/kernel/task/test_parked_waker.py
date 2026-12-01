"""Native Run wake eligibility, quiet parks, and reply admission."""

from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_commands, context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    OTHER_RUN_ID,
    OTHER_STEP_ID,
    RUN_ID,
    SOURCE,
    STEP_ID,
    delivery,
    exit_command,
    handle_operation,
    inbox,
    project_context_batch,
    state_with_prior_run,
    subscription,
    tool_operation,
    wait_registration,
    work_item,
)
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.native_active_run import native_active_run
from helpers.native_approval_contracts import resolve_native_approval
from helpers.python_values import python_value_ref
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallName,
)
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    CodeActionSpec,
    FileEventSource,
    MsgActionSpec,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.tool.handle_ready import HandleReady, ShellInvocationIdentity
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.events.models import EventState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkState
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.commands import RecordStepExit
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.kernel.run.idle import run_idle_view
from perdura.kernel.run.inbox_lane import (
    InboxLaneState,
    PendingLaneClassifier,
    pending_lane_from,
)
from perdura.kernel.run.inbox_models import RunInboxState
from perdura.kernel.run.inbox_step_input import consume_message_deliveries
from perdura.kernel.run.parked_waker import (
    holds_a_declared_waker,
)
from perdura.kernel.run.special_requests import RUN_COMPRESSION_REQUESTED
from perdura.kernel.run.task_grants import end_task_rules
from perdura.primitive.identities import (
    CommandId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)

_EMPTY_RUNINBOXSTATE = RunInboxState()
_EMPTY_WORKSTATE = WorkState()
_EMPTY_EVENTSTATE = EventState()
_EMPTY_OPERATIONSTATE = OperationState()


def _lanes(**special: StepMode) -> PendingLaneClassifier:
    def classify(
        state: InboxLaneState, run_id: RunId, message_id: MessageId
    ) -> StepMode:
        del state, run_id
        return special.get(str(message_id), StepMode.NORMAL)

    return classify


def _state(
    *,
    mode: StepMode = StepMode.NORMAL,
    inbox_state: RunInboxState | None = None,
    work: WorkState = _EMPTY_WORKSTATE,
    events: EventState = _EMPTY_EVENTSTATE,
    operations: OperationState = _EMPTY_OPERATIONSTATE,
) -> ContextState:
    state = state_with_prior_run(mode)
    return ContextState.model_validate(
        {
            **state.model_dump(mode="python"),
            "inbox": inbox_state
            if inbox_state is not None
            else inbox(delivery("unread-result", wake_eligible=False, position=1)),
            "work": work,
            "events": events,
            "operations": operations,
        }
    )


def _park(
    state: ContextState, command: RecordStepExit | None = None
) -> tuple[Message, ...]:
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.name == RECORD_STEP_EXIT
    )
    return definition.decision(exit_command() if command is None else command, state)


def _reports(batch: tuple[Message, ...]) -> tuple[StepReport, ...]:
    return tuple(
        StepReport.model_validate(item.data)
        for item in batch
        if item.meta.name == STEP_REPORT
    )


def _assert_quiet(batch: tuple[Message, ...]) -> None:
    assert _reports(batch) == ()
    assert any(run_idle_view(item) is not None for item in batch)


def _has_waker(state: ContextState, lanes: PendingLaneClassifier | None = None) -> bool:
    return holds_a_declared_waker(
        state,
        RUN_ID,
        pending_lane=lanes or _lanes(),
        definitions=context_message_registry(),
        operation_results_wake=True,
    )


def test_a_park_that_left_a_wake_never_result_unread_stays_parked() -> None:
    _assert_quiet(_park(_state()))


def test_wake_never_pending_does_not_accumulate_unread_at_park() -> None:
    _assert_quiet(
        _park(
            _state(
                inbox_state=inbox(
                    delivery("first", wake_eligible=False, position=1),
                    delivery("second", wake_eligible=False, position=2),
                )
            )
        )
    )


def test_a_bare_suspend_with_nothing_unread_mints_no_report_and_is_idle() -> None:
    _assert_quiet(_park(_state(inbox_state=RunInboxState())))


def test_a_delivery_the_step_itself_consumed_is_not_unread() -> None:
    _assert_quiet(
        _park(
            _state(
                inbox_state=inbox(
                    delivery(
                        "consumed",
                        wake_eligible=True,
                        position=1,
                        phase=RunInboxDeliveryPhase.CONSUMED,
                    )
                )
            )
        )
    )


def test_a_pending_wake_eligible_delivery_the_next_step_reads_is_the_waker() -> None:
    state = _state(
        inbox_state=inbox(delivery("inbound", wake_eligible=True, position=1))
    )
    assert _has_waker(state)
    assert _reports(_park(state)) == ()
    assert all(run_idle_view(item) is None for item in _park(state))


def test_a_wake_eligible_report_in_a_lane_no_step_reads_is_no_waker() -> None:
    state = _state(
        inbox_state=inbox(
            delivery("report", wake_eligible=True, position=1, name=STEP_REPORT)
        )
    )
    assert not _has_waker(state, _lanes(report=StepMode.MAINTENANCE))


def test_a_special_lane_item_that_demands_its_step_is_a_waker() -> None:
    state = _state(
        inbox_state=inbox(delivery("request", wake_eligible=True, position=1))
    )
    assert _has_waker(state, _lanes(request=StepMode.MAINTENANCE))


def test_a_registered_workitem_wait_exempts_the_park() -> None:
    state = _state(work=WorkState(items=(work_item(wait=wait_registration()),)))
    assert _has_waker(state)
    _assert_quiet(_park(state))


def test_an_open_item_without_a_wait_does_not_exempt() -> None:
    assert not _has_waker(_state(work=WorkState(items=(work_item(),))))


def test_a_prior_execution_wait_still_exempts_the_context_park() -> None:
    assert _has_waker(
        _state(work=WorkState(items=(work_item(wait=wait_registration(OTHER_RUN_ID)),)))
    )


_CODE_ACTION = CodeActionSpec(
    name="dispatch",
    program="print(1)",
    arguments_ref=python_value_ref("event-arguments"),
)


@pytest.mark.parametrize("action", [MsgActionSpec(text="ping")])
@pytest.mark.parametrize("registrar", [RUN_ID, OTHER_RUN_ID, None])
def test_an_active_timer_subscription_of_the_run_exempts_the_park(
    action: MsgActionSpec, registrar: RunId | None
) -> None:
    state = _state(events=subscription(action=action, registered_by=registrar))
    assert _has_waker(state)
    _assert_quiet(_park(state))


@pytest.mark.parametrize(
    "events",
    [
        subscription(cancelled=True),
        subscription(fire_count=1),
        "file-watch",
        subscription(action=_CODE_ACTION),
    ],
    ids=["cancelled", "spent", "file-watch", "code"],
)
def test_a_subscription_that_will_not_wake_this_run_does_not_exempt(
    events: EventState | str,
    tmp_path: Path,
) -> None:
    if events == "file-watch":
        events = subscription(
            source=FileEventSource(paths=("AGENTS.md",)),
            filesystem_source=prepared_host_watch_source(tmp_path),
        )
    assert isinstance(events, EventState)
    assert not _has_waker(_state(events=events))


@pytest.mark.parametrize("origin", [RUN_ID, OTHER_RUN_ID])
def test_an_unsettled_context_handle_operation_exempts_the_park(origin: RunId) -> None:
    state = _state(
        operations=OperationState(operations=(handle_operation(run_id=origin),))
    )
    assert _has_waker(state)
    _assert_quiet(_park(state))


@pytest.mark.parametrize(
    "operation",
    [
        handle_operation(phase=OperationPhase.SETTLED),
        handle_operation(through_handle=False),
    ],
    ids=["settled", "no-handle"],
)
def test_an_operation_that_will_post_no_ready_to_this_run_does_not_exempt(
    operation: OperationRecord,
) -> None:
    assert not _has_waker(_state(operations=OperationState(operations=(operation,))))


def test_a_special_steps_park_is_not_reported_as_unread() -> None:
    batch = _park(_state(mode=StepMode.MAINTENANCE))
    assert all(report.unread_at_park == 0 for report in _reports(batch))


def _production_lane() -> PendingLaneClassifier:
    return pending_lane_from(context_message_registry())


def test_only_deliveries_of_the_steps_own_lane_count_as_unread() -> None:
    state = _state(
        inbox_state=inbox(
            delivery(
                "compression",
                wake_eligible=False,
                position=1,
                name=RUN_COMPRESSION_REQUESTED,
            )
        )
    )
    assert not _has_waker(state, _production_lane())
    _assert_quiet(_park(state))


def test_the_production_lane_rule_still_counts_a_normal_lane_delivery() -> None:
    state = _state(
        inbox_state=inbox(
            delivery("normal", wake_eligible=True, position=1, name=MESSAGE_POSTED)
        )
    )
    assert _has_waker(state, _production_lane())


def test_another_runs_unread_delivery_is_not_this_runs_reason_to_resume() -> None:
    state = _state(
        inbox_state=inbox(
            delivery("prior", wake_eligible=True, position=1, run_id=OTHER_RUN_ID)
        )
    )
    assert not _has_waker(state)
    _assert_quiet(_park(state))


def _readiness():
    frame, row = delivery("ready", wake_eligible=True, position=1, name=HANDLE_READY)
    ready = HandleReady(
        operation_id=OperationId("read-handle"),
        context_id=CONTEXT_ID,
        owner_run_id=RUN_ID,
        identity=ShellInvocationIdentity(
            invocation_id="invocation", session_id="session", command=("true",)
        ),
        operation="shell.invocation",
        status=OperationOutcome.SUCCEEDED,
    )
    return frame.model_copy(update={"payload": ready.model_dump(mode="json")}), row


def _read_of(operation_id: str, run_id: RunId = RUN_ID) -> OperationRecord:
    return tool_operation(
        operation_id="result-read",
        tool_name="ShellInvocationHandle.get",
        run_id=run_id,
        step_id=STEP_ID if run_id == RUN_ID else OTHER_STEP_ID,
        syscall_name=SyscallName(OperationOperation.RESULT_READ.value),
        arguments={"operation_id": operation_id},
        result_value={"kind": "succeeded", "result": {"value": "ok"}},
    )


@pytest.mark.parametrize("reader", [RUN_ID, OTHER_RUN_ID])
def test_a_readiness_read_in_the_context_neither_wakes_nor_is_unread(
    reader: RunId,
) -> None:
    state = _state(
        inbox_state=inbox(_readiness()),
        operations=OperationState(operations=(_read_of("read-handle", reader),)),
    )
    assert not _has_waker(state)
    _assert_quiet(_park(state))


@pytest.mark.parametrize("operation_id,run_id", [("another-handle", RUN_ID)])
def test_a_readiness_the_step_never_read_is_still_its_waker(
    operation_id: str, run_id: RunId
) -> None:
    state = _state(
        inbox_state=inbox(_readiness()),
        operations=OperationState(operations=(_read_of(operation_id, run_id),)),
    )
    assert _has_waker(state)


async def test_step_exit_commits_through_the_native_actor_and_reducer(
    tmp_path: Path,
) -> None:
    async with native_active_run(tmp_path) as (opened, context_id, run_id, step_id):
        command = exit_command().model_copy(
            update={
                "context_id": context_id,
                "run_id": run_id,
                "step_id": step_id,
                "occurred_at": OccurredAt(7),
                "source": SOURCE,
            }
        )
        await opened.commands.submit(
            context_id,
            Command(
                command_id=CommandId("native-park"), name=RECORD_STEP_EXIT, data=command
            ),
            deadline=actor_test_deadline(),
        )
        state = await opened.contexts.snapshot(context_id)
        assert state.run(run_id).phase is RunPhase.WAITING
        assert state.step(step_id).terminal.kind is StepTerminalKind.COMPLETED
        assert isinstance(state.step(step_id).terminal.output.value, type(None))


def test_canonical_interaction_lifecycle_supplies_only_live_wakers() -> None:
    permission = PermissionRequest(
        requirements=(
            PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=InstanceId("instance-1"), context_id=CONTEXT_ID
                ),
                level=PermissionLevel.READ,
            ),
        ),
        reason="Read the requested Context",
    )
    approval = resolve_native_approval(ApprovalDecision.DENY, (permission,))
    assert _has_waker(approval.before)
    # The answer is itself a real pending wake until its delivery is consumed.
    assert _has_waker(approval.after)
    consumed = approval.after.model_copy(
        update={
            "inbox": consume_message_deliveries(
                approval.after.inbox, MessageId("approval-response")
            )
        }
    )
    assert not _has_waker(consumed)

    stale = end_task_rules(approval.before)
    assert not _has_waker(stale)
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.name == POST_MESSAGE
    )
    request = PostCommunicationMessage(
        channel_id=operator_channel_id(CONTEXT_ID),
        sender_endpoint_id=context_endpoint_id(CONTEXT_ID),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            request=ConfirmationRequest(
                intent=InteractionIntent.CONFIRMATION,
                title="Choose the next action",
                body="Continue with the revised task?",
            ),
        ),
        attachments=(),
        message_id=MessageId("current-human-request"),
        occurred_at=OccurredAt(6),
        reply_to=None,
        origin=CommunicationOrigin(
            context_id=CONTEXT_ID, run_id=RUN_ID, step_id=STEP_ID
        ),
    )
    assert definition.authorizer(request, stale)
    current = project_context_batch(stale, definition.decision(request, stale))
    assert _has_waker(current)
