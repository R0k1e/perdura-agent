"""Continuation contracts at the native planner, inbox and actual Actor boundaries.

The historical filename is retained for reviewability. Context owns persistent
state; the Run planner selects one continuation and the real Loop admits it.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from time import time

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.communication_state import operator_channel_state
from helpers.compound_context_facts import observations
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import responsible_descriptor
from helpers.conversation_state import conversation_of
from helpers.long_context_history import MODEL_ID, long_context
from helpers.namespace_snapshots import namespace_snapshot, retained_turn
from helpers.native_active_run import create_native_context, native_active_run
from helpers.native_external_runs import native_external_runs
from helpers.native_run_communication import FamilyContext
from helpers.native_run_execution import (
    NATIVE_EXECUTION_CONFIG,
    NativeExecutionProjection,
    build_native_execution_supervisor,
)
from helpers.python_values import python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.runtime_context import runtime_context
from hypothesis import example, given, settings
from hypothesis import strategies as st
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_transform import MESSAGE_POSTED, AgentViewContext
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ModelToolCall,
    ProviderErrorCode,
    UsageMetrics,
)
from perdura.abi.plugin.tool_result import (
    PLUGIN_TOOL_RESULT_VISIBILITY,
    PluginToolResultPayload,
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import HandleReady, ShellInvocationIdentity
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import (
    ADMIT_RUN,
    OPEN_CONTEXT,
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.context.work.message_wait_admission import (
    positioned_work_wait_registrations,
)
from perdura.kernel.context.work.messages import WORK_WAIT_RESOLVED
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
    WorkWaitResolved,
)
from perdura.kernel.context.work.wait import MessageMatch, MessageWorkWait
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.code_history_state import advance_code_history_window
from perdura.kernel.execution.directives import StepExecutionReport
from perdura.kernel.execution.execution_identity import derive_step_report_message_id
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    CancellationMode,
    ErrorCategory,
    StepCompletedExit,
    StepError,
    StepExecutionRecord,
    StepExitKind,
    StepFailedExit,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.execution.sandbox_errors import TaskEnvironmentUnavailable
from perdura.kernel.execution.step_decision import PARSER_VERSION
from perdura.kernel.execution.step_interruption import (
    StepExecutionEvidence,
    StepFailureOrigin,
)
from perdura.kernel.execution.step_prompt_record import derive_step_prompt_record
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.idempotency import derive_downstream_command_id
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.admission_wait_facts import admission_wait_messages
from perdura.kernel.run.commands import (
    CancelRun,
    FailRun,
    RecordStepExit,
    RunContinue,
    RunFail,
    RunReturn,
    RunWait,
    StartStep,
)
from perdura.kernel.run.compression_continuation import compression_request_continuation
from perdura.kernel.run.context_budget_unrelievable import (
    RecordContextBudgetUnrelievable,
)
from perdura.kernel.run.continuation import RunContinuation
from perdura.kernel.run.continuation_planner import (
    CurrentStateRunContinuationPlanner,
    RunAdmissionFailure,
    RunStepAdmission,
)
from perdura.kernel.run.definitions import CANCEL_RUN, RECORD_STEP_EXIT, START_STEP
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.fault_policy import (
    RunChildFaultStage,
    build_pre_step_failure_command,
    run_child_fault,
)
from perdura.kernel.run.final_failure import awaits_system_recovery
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.inbox_models import RunInboxState
from perdura.kernel.run.inbox_projection import project_run_inbox
from perdura.kernel.run.maintenance_continuation import (
    maintenance_request_continuation,
    no_maintenance_continuation,
)
from perdura.kernel.run.messages import (
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunStarted,
    StepExitRecorded,
)
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.special_requests import (
    RUN_COMPRESSION_REQUESTED,
    RequestRunCompression,
    RequestRunMaintenance,
)
from perdura.kernel.run.transcript import (
    render_generation_turn,
    retained_turns_compactable_source,
    run_generation_turns,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    digest_retained_input,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepSeq,
    WorkItemId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:native-continuation"),
)
_CHANNEL = ChannelId("operator-channel")
_SHORTER_INDEX = "Steps 0-2 initialized values."
_COMPACTION_SOURCE_MARKER = "fixture-compaction-source-9f3c2a"


def _definitions():
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=MessageGuideContributionRegistry(),
        additional_presentations=(),
    )
    registry.close()
    definitions, _ = compose_effective_message_definition_registry(registry)
    return definitions


def _history(
    count=0,
    *,
    floor=0,
    bound=10,
    ceiling=30,
    early_mailbox="m",
    late_mailbox=None,
    retained_mailbox=None,
    code_lines=1,
):
    """Only recorded native data; no command, admission or transition authority."""
    recorded = long_context(
        runs=1, steps_per_run=max(count + 1, 2), messages_per_run=0
    ).state
    steps = []
    operations = []
    prompts = []
    template = recorded.operations.operations[0]
    for index, original in enumerate(recorded.steps[:count]):
        execution = original.execution.model_copy(
            update={
                "canonical_code": f"value_{index} = {index}\n" * code_lines,
                "execution_result": StepOutput(value=None),
                "tool_calls": (),
            }
        )
        step = original.model_copy(
            update={
                "execution": execution,
                "terminal": StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=None),
                    error=None,
                ),
                "inbox_message_ids": (),
                "wake_message_ids": (),
            }
        )
        steps.append(
            step,
        )
        snapshot = namespace_snapshot(
            retained=()
            if retained_mailbox is None
            else tuple(
                retained_turn(
                    str(original.run_id),
                    prior,
                    mailbox=retained_mailbox,
                    completion=None,
                )
                for prior in range(floor, index)
            ),
            observation=AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            ),
            mailbox=late_mailbox
            if index == count - 1 and late_mailbox is not None
            else early_mailbox,
        ).model_copy(
            update={
                "current_inbox_message_ids": (),
                "current_step_index": StepSeq(index),
            }
        )
        prompts.append(derive_step_prompt_record(snapshot, step_id=step.step_id))
        operations.append(
            template.model_copy(
                update={
                    "operation_id": OperationId(
                        derive_operation_id(
                            step_id=str(step.step_id),
                            operation_ordinal=DECISION_OPERATION_ORDINAL,
                        )
                    ),
                    "origin": StepOperationOrigin(step_id=step.step_id),
                    "request_message_id": MessageId(f"decision-{index}"),
                    "phase": OperationPhase.REQUEST_COMMITTED,
                    "outcome": None,
                    "terminal_message_id": None,
                    "terminal_at": None,
                    "result": None,
                    "error": None,
                }
            )
        )
    window = RetainedTurnWindow.jumping(bound=bound, ceiling=ceiling, floor=floor)
    history = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(floor),
        retained_turn_window=window,
        steps=tuple(step for step in steps if step.seq < floor),
    )
    run = recorded.runs[0].model_copy(
        update={"step_ids": tuple(step.step_id for step in steps)}
    )
    current = recorded.model_copy(
        update={
            "runs": (run,),
            "steps": tuple(steps),
            "inbox": RunInboxState(),
            "operations": OperationState(operations=tuple(operations)),
            "step_prompts": StepPromptState(records=tuple(prompts)),
            "communication": operator_channel_state(
                str(recorded.record.context_id), channel_id=_CHANNEL
            ),
            "work": WorkState(),
            "conversation": conversation_of(
                tuple(steps), code_history=history, latest_window=window
            ),
        }
    )
    return ContextState.model_validate(current.model_dump(mode="python"))


def _planner(
    *,
    bound=10,
    ceiling=30,
    budget=1_000_000,
    keep=1,
    model_id=MODEL_ID,
    maintenance=maintenance_request_continuation,
):
    return CurrentStateRunContinuationPlanner(
        message_definitions=_definitions(),
        retained_turn_window=RetainedTurnWindow.jumping(
            bound=bound, ceiling=ceiling, floor=0
        ),
        compactable_prefix_mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        context_budget_measured_factor=0.95,
        context_budget_estimated_factor=0.92,
        model_context_windows={model_id: budget},
        code_context_keep_steps=keep,
        replay_retained_calls=False,
        maintenance_planner=maintenance,
    )


def test_a_planner_rejects_a_bounded_configuration_template():
    with pytest.raises(ValueError, match=r"template.*UNBOUNDED or JUMPING"):
        CurrentStateRunContinuationPlanner(
            message_definitions=_definitions(),
            retained_turn_window=RetainedTurnWindow.bounded(10),
            compactable_prefix_mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
            context_budget_measured_factor=0.95,
            context_budget_estimated_factor=0.92,
            model_context_windows={},
            code_context_keep_steps=1,
            replay_retained_calls=False,
        )


def _plan(state, planner=None):
    state = ContextState.model_validate(state.model_dump(mode="python"))
    run = state.runs[0]
    return (planner or _planner()).plan(
        state,
        run,
        enabling_message_id=run.transition_message_id,
        occurred_at=run.transitioned_at,
    )


def _message(identity, name, data, at=12, *, reply_to=None):
    return Message(
        meta=MessageMeta(
            id=MessageId(identity),
            name=name,
            source=_SOURCE,
            at=OccurredAt(at),
            reply_to=reply_to,
        ),
        data=data,
    )


def _project(state, *messages):
    definitions = _definitions()
    for index, message in enumerate(messages, start=int(state.log_position) + 1):
        state = state.model_copy(
            update={
                "inbox": project_run_inbox(
                    state,
                    position=LogPosition(index),
                    schema_version=SchemaVersion(1),
                    message=message,
                    definitions=definitions,
                ),
                "log_position": LogPosition(index),
            }
        )
    return ContextState.model_validate(state.model_dump(mode="python"))


def _waiting(state):
    return state.with_execution(
        state.runs[0].model_copy(update={"phase": RunPhase.WAITING})
    )


def _wake_ids(state):
    return next_step_wake_message_ids(
        state, state.runs[0], pending_lane_from(_definitions()), _definitions()
    )


def _post(
    identity="reply", *, channel=_CHANNEL, own=False, reply_to=None, content=None
):
    return _message(
        identity,
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=channel,
            sender_endpoint_id=context_endpoint_id("long-context")
            if own
            else dashboard_endpoint_id("long-context"),
            content=content
            or TextMessageContent(kind=MessageContentKind.TEXT, text="Continue"),
            attachments=(),
        ),
        reply_to=reply_to,
    )


def _work_wait(state):
    return WorkState(
        items=(
            WorkItemRecord(
                work_item_id=WorkItemId("work"),
                context_id=state.record.context_id,
                goal="Await reply",
                phase=WorkPhase.ACTIVE,
                active_wait=WorkWaitRegistration(
                    run_id=state.runs[0].invocation.run_id,
                    registration_id=MessageId("registered"),
                    registration_position=LogPosition(1),
                    wait=MessageWorkWait(
                        matches=(MessageMatch(reply_to=MessageId("request")),)
                    ),
                ),
            ),
        )
    )


def test_native_first_step_selects_the_complete_eligible_inbox_stably():
    state = _history()
    member = _post()
    hidden = _post("hidden", channel=ChannelId("foreign"))
    state = _project(state, member, hidden)
    first = _plan(state)
    assert first == _plan(state)
    assert isinstance(first, RunStepAdmission)
    assert first.inbox_message_ids == (member.meta.id,)
    assert first.wake_message_ids == (member.meta.id,)
    assert first.retained_turn_window.bound == 10
    assert state.runs[0].attempt == AttemptOrdinal(1)


def test_active_run_replans_from_the_latest_current_state():
    old = _history()
    assert isinstance(_plan(old), RunStepAdmission)
    latest = _project(old, _post("latest"))
    admission = _plan(latest)
    assert isinstance(admission, RunStepAdmission)
    assert admission.inbox_message_ids == (MessageId("latest"),)
    assert _plan(old).inbox_message_ids == ()


@pytest.mark.parametrize(
    ("owner", "transition", "expected"),
    (
        (ContextId("long-context"), WorkChangeTransition.STARTED, ()),
        (ContextId("other-context"), WorkChangeTransition.STARTED, ()),
        (
            ContextId("long-context"),
            WorkChangeTransition.WAIT_RESOLVED,
            (MessageId("work-event"),),
        ),
    ),
)
def test_work_lines_wake_only_for_the_owners_wait_outcome(owner, transition, expected):
    state = _waiting(_history(1))
    message = _message(
        "work-event",
        CONTEXT_CHANGED,
        ContextChanged(
            lines=(
                WorkChangeLine(
                    transition=transition, goal="External work", owner_context_id=owner
                ),
            )
        ),
    )
    state = _project(state, message)
    assert _wake_ids(state) == expected


@pytest.mark.parametrize(
    ("mode", "expected_count"),
    ((StepMode.NORMAL, 1), (StepMode.COMPRESSION, 0), (StepMode.MAINTENANCE, 0)),
)
def test_positioned_message_waits_are_selected_by_step_mode(mode, expected_count):
    state = _history()
    selected = positioned_work_wait_registrations(
        mode=mode,
        work=_work_wait(state),
        registration_positions={MessageId("registered"): LogPosition(1)},
    )
    assert len(selected) == expected_count


def test_step_admission_atomically_resolves_consumed_reply_before_start():
    state = _history()
    response = _post(reply_to=MessageId("request"))
    state = _project(state.model_copy(update={"work": _work_wait(state)}), response)
    admission = _plan(state)
    assert isinstance(admission, RunStepAdmission)
    command = StartStep(
        context_id=state.record.context_id,
        run_id=state.runs[0].invocation.run_id,
        step_id=state.record.context_id + ":step",
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        inbox_message_ids=admission.inbox_message_ids,
        wake_message_ids=admission.wake_message_ids,
        retained_turn_window=admission.retained_turn_window,
        message_id=MessageId("started"),
        occurred_at=OccurredAt(14),
        source=_SOURCE,
    )
    definition = next(
        item
        for item in context_command_definitions(
            NATIVE_EXECUTION_CONFIG,
            message_definitions=_definitions(),
            skill_is_effective=no_effective_skills,
            delivery_policies=fixture_delivery_policy,
        )
        if item.name == START_STEP
    )
    committed = definition.decision(command, state)
    notice, started = observations(committed)
    assert notice.meta.name == CONTEXT_CHANGED
    assert started.meta.name == STEP_STARTED
    (resolution,) = admission_wait_messages(started)
    assert resolution.meta.name == WORK_WAIT_RESOLVED
    assert isinstance(resolution.data, WorkWaitResolved)
    assert resolution.data.resolution_ids == (response.meta.id,)
    assert resolution.data.work_item_id == WorkItemId("work")


def test_interaction_response_resumes_waiting_run_in_same_attempt():
    state = _waiting(_history(1))
    run = state.runs[0]
    request = _post(
        "request",
        own=True,
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=state.record.context_id,
            run_id=run.invocation.run_id,
            request=ApprovalRequest(
                goal_epoch=state.record.permission_goal_epoch,
                intent=InteractionIntent.APPROVAL,
                title="Approve",
                permissions=(
                    PermissionRequest(
                        requirements=(
                            PermissionRequirement(
                                object=FilesystemPermissionObject(
                                    instance_id=LOCAL_INSTANCE_ID,
                                    namespace=FilesystemNamespace.HOST,
                                    owner_context_id=None,
                                    path="/fixture/report",
                                ),
                                level=PermissionLevel.READ,
                            ),
                        ),
                        reason="test approval",
                    ),
                ),
            ),
        ),
    )
    response = _post(
        "approved",
        reply_to=request.meta.id,
        content=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
            ),
        ),
    )
    posted = tuple(
        PostedCommunicationMessage(
            message_id=m.meta.id,
            origin=m.data.origin,
            channel_id=m.data.channel_id,
            sender_endpoint_id=m.data.sender_endpoint_id,
            content=m.data.content,
            attachments=(),
            reply_to=m.meta.reply_to,
            occurred_at=m.meta.at,
        )
        for m in (request, response)
    )
    state = state.model_copy(
        update={
            "communication": state.communication.model_copy(update={"messages": posted})
        }
    )
    state = _project(state, response)
    assert _wake_ids(state) == (response.meta.id,)
    assert state.runs[0].attempt == run.attempt == AttemptOrdinal(1)
    assert _wake_ids(state) == _wake_ids(state)


def _ready(state, identity="ready", *, owner=None):
    return _message(
        identity,
        HANDLE_READY,
        HandleReady(
            operation_id=OperationId("async-operation"),
            context_id=state.record.context_id,
            owner_run_id=owner or state.runs[0].invocation.run_id,
            identity=ShellInvocationIdentity(
                invocation_id="invocation",
                session_id="session",
                command=("printf", "done"),
            ),
            operation="shell.invocation",
            status=OperationOutcome.SUCCEEDED,
        ),
    )


def test_handle_ready_resumes_only_its_waiting_owner_run():
    state = _waiting(_history(1))
    other = _ready(state, "other-ready", owner=RunId("other"))
    own = _ready(state)
    state = _project(state, other, own)
    assert _wake_ids(state) == (own.meta.id,)


@pytest.mark.parametrize("before_suspend", (False, True))
def test_readiness_resumes_the_owner_whenever_it_lands_around_suspend(before_suspend):
    state = _history(1)
    ready = _ready(state)
    if before_suspend:
        state = _waiting(_project(state, ready))
    else:
        state = _project(_waiting(state), ready)
    assert _wake_ids(state) == (ready.meta.id,)


def test_pre_suspend_self_message_advances_waiting_run():
    state = _history(1)
    own = _post("own-unread", own=True)
    state = _waiting(_project(state, own))
    assert _wake_ids(state) == (own.meta.id,)
    assert state.runs[0].attempt == AttemptOrdinal(1)


def test_parked_run_woken_by_new_reply():
    reply = _post()
    state = _project(_waiting(_history(1)), reply)
    assert _wake_ids(state) == (reply.meta.id,)


def test_media_message_wakes_like_text():
    media = _post(
        "media",
        content=MediaMessageContent(
            kind=MessageContentKind.MEDIA, caption="pic", media_type="image/png"
        ),
    )
    state = _project(_waiting(_history(1)), media)
    assert _wake_ids(state) == (media.meta.id,)


@settings(max_examples=60)
@example([])
@example([(False, False)])
@example([(True, True)])
@given(st.lists(st.tuples(st.booleans(), st.booleans()), max_size=10))
def test_waiting_actor_wakes_iff_external_context_is_pending(specs):
    state = _waiting(_history(1))
    for index, (member, consumed) in enumerate(specs):
        message = _post(
            f"post-{index}", channel=_CHANNEL if member else ChannelId("foreign")
        )
        state = _project(state, message)
        if consumed and state.inbox.deliveries_of_message(message.meta.id):
            state = state.model_copy(
                update={
                    "inbox": state.inbox.model_copy(
                        update={
                            "deliveries": tuple(
                                delivery.model_copy(
                                    update={"phase": RunInboxDeliveryPhase.CONSUMED}
                                )
                                if delivery.message_id == message.meta.id
                                else delivery
                                for delivery in state.inbox.deliveries
                            )
                        }
                    )
                }
            )
    expected = tuple(
        MessageId(f"post-{index}")
        for index, (member, consumed) in enumerate(specs)
        if member and not consumed
    )
    assert _wake_ids(state) == expected
    assert bool(_wake_ids(state)) is any(
        member and not consumed for member, consumed in specs
    )


def test_waiting_run_not_woken_by_its_own_lifecycle_facts():
    state = _waiting(_history(1))

    run = state.runs[0]
    changed = _message(
        "lifecycle", RUN_STARTED, RunStarted(run_id=run.invocation.run_id)
    )
    assert _wake_ids(_project(state, changed)) == ()


def test_waiting_run_is_not_woken_by_a_synchronous_plugin_tool_result():
    # Use the plugin's actual typed registration; synchrony is its wake policy.
    registry = MessageDefinitionRegistry()
    definition = build_plugin_tool_result_definition(
        PluginName("im"), scope=MessageScope.CONTEXT
    )
    registry.register(definition)
    registry.register_presentation(
        definition.name,
        build_plugin_tool_result_presentation(PluginName("im")),
        owner="test",
        visibility=PLUGIN_TOOL_RESULT_VISIBILITY,
    )
    registry.close()
    definitions, _ = compose_effective_message_definition_registry(registry)
    state = _waiting(_history(1))
    operation = state.operations.operations[0]
    payload = PluginToolResultPayload(
        operation_id=operation.operation_id,
        tool_name="im.send",
        result=SyscallResult(value={"ok": True}),
    )
    message = _message("sync-result", definition.name, payload)
    inbox = project_run_inbox(
        state,
        position=LogPosition(1),
        schema_version=SchemaVersion(1),
        message=message,
        definitions=definitions,
    )
    assert len(inbox.deliveries) == 1
    projected = state.model_copy(update={"inbox": inbox})
    assert all(
        not context_input_wakes(
            projected, delivery.message_id, definitions, run_id=delivery.run_id
        )
        for delivery in inbox.deliveries
    )


def _with_special_last(state, mode, *, failed=False):
    step = state.steps[-1]
    terminal = (
        StepTerminal(
            kind=StepTerminalKind.FAILED,
            output=None,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Failed"),
                agent_sentence="Failed",
                location="test",
            ),
            failure_origin=StepFailureOrigin.LIVE,
        )
        if failed
        else step.terminal
    )
    execution = (
        step.execution.model_copy(update={"execution_result": None})
        if failed
        else step.execution
    )
    steps = (
        *state.steps[:-1],
        step.model_copy(
            update={"mode": mode, "terminal": terminal, "execution": execution}
        ),
    )
    return state.model_copy(update={"steps": steps})


def test_always_failing_compression_runs_three_rounds_per_attempt():
    specs = [(1, StepMode.NORMAL)] * 3
    rounds = {}
    planner = _planner(
        bound=0, ceiling=0, budget=2000, maintenance=no_maintenance_continuation
    )
    for attempt in (1, 2):
        if attempt == 2:
            specs.append((attempt, StepMode.NORMAL))
        for _ in range(8):
            state = _history(len(specs), bound=0, ceiling=0, code_lines=200)
            steps = []
            for step, (recorded_attempt, mode) in zip(state.steps, specs, strict=True):
                item = _with_special_last(
                    state.model_copy(update={"steps": (step,)}),
                    mode,
                    failed=mode is StepMode.COMPRESSION,
                ).steps[0]
                steps.append(
                    item.model_copy(
                        update={"attempt": AttemptOrdinal(recorded_attempt)}
                    )
                )
            state = state.model_copy(
                update={
                    "steps": tuple(steps),
                    "runs": (
                        state.runs[0].model_copy(
                            update={"attempt": AttemptOrdinal(attempt)}
                        ),
                    ),
                }
            )
            continuation = _plan(state, planner)
            compressed = isinstance(continuation, RunContinuation) and isinstance(
                continuation.command.data, RequestRunCompression
            )
            if not compressed:
                # Exhausted rounds leave the recorded last resort, never a
                # silent admission of the crossing prompt.
                assert isinstance(continuation, RunContinuation)
                assert isinstance(
                    continuation.command.data, RecordContextBudgetUnrelievable
                )
            rounds[attempt] = rounds.get(attempt, 0) + int(compressed)
            specs.append(
                (attempt, StepMode.COMPRESSION if compressed else StepMode.NORMAL)
            )
            if compressed:
                specs.append((attempt, StepMode.NORMAL))
    assert rounds == {1: 3, 2: 3}


def test_a_compression_step_forces_the_floor_to_advance_on_the_next_admission():
    state = _with_special_last(_history(8, bound=3, ceiling=10), StepMode.COMPRESSION)
    admission = _plan(
        state, _planner(bound=3, ceiling=10, maintenance=no_maintenance_continuation)
    )
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window == RetainedTurnWindow.jumping(
        bound=3, ceiling=10, floor=5
    )


@pytest.mark.anyio
async def test_a_crossing_after_compression_fits_without_undoing_the_forced_floor():
    state = _with_special_last(_history(8, bound=3, ceiling=10), StepMode.COMPRESSION)
    planner = _planner(
        bound=3, ceiling=10, budget=1, maintenance=no_maintenance_continuation
    )
    crossing = _plan(state, planner)
    assert isinstance(crossing, RunContinuation)
    assert not isinstance(crossing.command.data, RequestRunCompression)
    assert isinstance(crossing.command.data, RecordContextBudgetUnrelievable)
    context = FamilyContext(state)
    await context.submit(crossing.command)
    admission = _plan(context.state, planner)
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window.floor >= 5


def _code_heavy_history(count: int) -> ContextState:
    """Every Step evicted into a Code History large enough to relieve."""

    return _history(count, bound=0, ceiling=0, code_lines=200)


def _code_heavy_planner(**options) -> CurrentStateRunContinuationPlanner:
    return _planner(bound=0, ceiling=0, budget=4000, **options)


def test_a_run_without_commitment_authority_never_becomes_due():
    continuation = _plan(
        _code_heavy_history(10),
        _code_heavy_planner(maintenance=no_maintenance_continuation),
    )
    assert isinstance(continuation, RunContinuation)
    assert isinstance(continuation.command.data, RequestRunCompression)


@pytest.mark.parametrize("failed", (False, True))
def test_maintenance_cadence_counts_from_the_last_round_whatever_its_exit(failed):
    state = _history(15, bound=3, ceiling=10)
    special = _with_special_last(
        state.model_copy(update={"steps": state.steps[:11]}),
        StepMode.MAINTENANCE,
        failed=failed,
    ).steps[-1]
    state = state.model_copy(
        update={"steps": (*state.steps[:10], special, *state.steps[11:])}
    )
    continuation = maintenance_request_continuation(
        state,
        state.runs[0],
        definitions=_definitions(),
        enabling_message_id=MessageId("latest"),
        occurred_at=OccurredAt(15),
    )
    assert continuation is not None
    request = continuation.command.data
    assert isinstance(request, RequestRunMaintenance)
    assert tuple(int(ref.step_index) for ref in request.evidence_steps) == (
        11,
        12,
        13,
        14,
    )
    assert tuple(ref.step_id for ref in request.evidence_steps) == tuple(
        step.step_id for step in state.steps[11:]
    )


def test_both_conditions_at_once_fires_exactly_one_maintenance_request():
    state = _history(11, bound=3, ceiling=10, early_mailbox="m" * 2000)
    continuation = _plan(state, _planner(bound=3, ceiling=10, budget=500))
    assert isinstance(continuation, RunContinuation)
    request = continuation.command.data
    assert isinstance(request, RequestRunMaintenance)
    assert tuple(int(ref.step_index) for ref in request.evidence_steps) == tuple(
        range(11)
    )
    assert request.effective_interval_steps == 11


def test_terminal_step_schedules_one_persisted_compression_request():
    state = _code_heavy_history(3)
    planner = _planner(
        bound=0, ceiling=0, budget=2000, maintenance=no_maintenance_continuation
    )
    continuation = _plan(state, planner)
    assert isinstance(continuation, RunContinuation)
    request = continuation.command.data
    assert isinstance(request, RequestRunCompression)
    assert request.plan.source_step_range.end_step_index == StepSeq(1)
    assert request.plan.keep_steps == 1
    assert continuation == _plan(state, planner)


def _read_heavy_history(
    count: int, *, bound: int = 10, floor: int = 0, code_lines: int = 1
):
    """Each turn retains a long output its own prompt also carried."""

    mailbox = "m" * (2000 if bound == 10 else 8000)
    return _history(
        count,
        floor=floor,
        bound=bound,
        early_mailbox=mailbox,
        retained_mailbox=mailbox,
        code_lines=code_lines,
    )


def test_a_crossing_the_bound_answers_jumps_without_compacting():
    state = _read_heavy_history(18)
    assert len(state.conversation.code_history.raw_tail) == 0
    admission = _plan(
        state, _planner(budget=7000, maintenance=no_maintenance_continuation)
    )
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window == RetainedTurnWindow.jumping(
        bound=10, ceiling=30, floor=8
    )


def test_an_entry_count_over_keep_steps_does_not_ask_for_compaction():
    state = _read_heavy_history(13, bound=3, floor=3, code_lines=200)
    assert len(state.conversation.code_history.raw_tail) == 3
    admission = _plan(
        state, _planner(bound=3, budget=20000, maintenance=no_maintenance_continuation)
    )
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window.floor == 10


def test_a_crossing_compaction_cannot_close_still_compacts_the_whole_code_history():
    state = _read_heavy_history(18)
    continuation = _plan(
        state, _planner(budget=4000, maintenance=no_maintenance_continuation)
    )
    assert isinstance(continuation, RunContinuation)
    request = continuation.command.data
    assert isinstance(request, RequestRunCompression)
    assert request.plan.keep_steps == 0
    assert request.plan.source_step_range.end_step_index == StepSeq(7)


@pytest.mark.anyio
async def test_an_unrelievable_crossing_records_the_fact_and_lands_at_the_smallest_fit():
    state = _read_heavy_history(18)
    # Right after a Compression Step no other compaction is available.
    state = _with_special_last(state, StepMode.COMPRESSION)
    planner = _planner(budget=4000)
    crossing = _plan(state, planner)
    assert isinstance(crossing, RunContinuation)
    request = crossing.command.data
    assert isinstance(request, RecordContextBudgetUnrelievable)
    assert request.run_id == state.runs[0].invocation.run_id
    assert request.crossing.step_index == StepSeq(18)
    assert request.crossing.context_window == 4000
    context = FamilyContext(state)
    await context.submit(crossing.command)
    admission = _plan(context.state, planner)
    assert isinstance(admission, RunStepAdmission)
    floor = admission.retained_turn_window.floor
    assert floor is not None
    assert 8 < floor < 18


def test_no_single_step_nibble_once_the_jump_lands():
    state = _history(18, floor=8, retained_mailbox="m" * 2000)
    admission = _plan(state, _planner(budget=7000))
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window.floor == 8


def test_compaction_counts_the_turns_the_jump_evicts():
    state = _read_heavy_history(10, bound=3, code_lines=200)
    assert state.conversation.code_history.raw_tail == ()
    continuation = _plan(
        state, _planner(bound=3, budget=12000, maintenance=no_maintenance_continuation)
    )
    assert isinstance(continuation, RunContinuation)
    request = continuation.command.data
    assert isinstance(request, RequestRunCompression)
    assert request.plan.source_step_range.end_step_index == StepSeq(5)


def test_maintenance_rides_a_budget_jump_with_headroom_and_the_jump_follows():
    planner = _planner(bound=3, budget=20000)
    continuation = _plan(_read_heavy_history(10, bound=3, code_lines=200), planner)
    assert isinstance(continuation, RunContinuation)
    assert isinstance(continuation.command.data, RequestRunMaintenance)
    after = _plan(
        _with_special_last(
            _read_heavy_history(11, bound=3, code_lines=200), StepMode.MAINTENANCE
        ),
        planner,
    )
    assert isinstance(after, RunStepAdmission)
    assert after.retained_turn_window.floor == 8


def test_a_completed_maintenance_step_does_not_ask_to_continue():
    state = _with_special_last(_history(11), StepMode.MAINTENANCE)
    continuation = maintenance_request_continuation(
        state,
        state.runs[0],
        definitions=_definitions(),
        enabling_message_id=MessageId("maintenance-ended"),
        occurred_at=OccurredAt(15),
    )
    assert continuation is None
    admission = _plan(state)
    assert isinstance(admission, RunStepAdmission)
    assert admission.mode is StepMode.NORMAL
    assert state.runs[0].phase is RunPhase.RUNNING


def test_maintenance_rides_a_step_when_headroom_exists_and_the_request_is_not_lost():
    state = _code_heavy_history(10)
    planner = _code_heavy_planner()
    continuation = _plan(state, planner)
    assert isinstance(continuation, RunContinuation)
    request = continuation.command.data
    assert isinstance(request, RequestRunMaintenance)
    assert tuple(int(ref.step_index) for ref in request.evidence_steps) == tuple(
        range(10)
    )
    assert request.effective_interval_steps == 10
    # One completed isolated round ends the cadence, while the original
    # resource pressure still asks for its deferred Compression.
    state = _with_special_last(_code_heavy_history(11), StepMode.MAINTENANCE)
    after = _plan(state, planner)
    assert isinstance(after, RunContinuation)
    assert isinstance(after.command.data, RequestRunCompression)


@pytest.mark.parametrize(
    ("mode", "resumes"), ((StepMode.NORMAL, True), (StepMode.MAINTENANCE, False))
)
def test_a_waiting_run_resumes_only_for_a_wake_its_next_step_reads(mode, resumes):
    state = _with_special_last(_waiting(_history(1)), mode)
    step = state.steps[0]
    report = _message(
        "failed-report",
        STEP_REPORT,
        StepReport(
            context_id=state.record.context_id,
            run_id=step.run_id,
            step_id=step.step_id,
            index=step.seq,
            mode=mode,
            outcome=StepReportOutcome.FAILED,
            error=StepError(
                category=ErrorCategory.POLICY_DENIED,
                developer=DeveloperDiagnostic(summary="no call"),
                agent_sentence="no call",
                location="kernel.test",
            ),
        ),
    )
    state = _project(state, report)
    assert _wake_ids(state) == ((report.meta.id,) if resumes else ())
    assert (
        report.meta.id
        in pending_inbox_ids_for_mode(
            state, state.runs[0], StepMode.NORMAL, pending_lane_from(_definitions())
        )
    ) is resumes


def test_a_run_environment_that_could_not_be_built_is_restarted_to_the_ceiling():
    state = _history()
    run = state.runs[0]
    failures = []
    for error in (
        TaskEnvironmentUnavailable("shared_cache: uv failed"),
        RuntimeError("the Runs own failure"),
    ):
        fault = run_child_fault(
            context_id=state.record.context_id,
            run_id=run.invocation.run_id,
            attempt=run.attempt,
            stage=RunChildFaultStage.DISPATCH,
            error=error,
        )
        command = build_pre_step_failure_command(
            anchor_message_id=MessageId("anchor"),
            occurred_at=OccurredAt(2),
            fault=fault,
            execution_evidence=StepExecutionEvidence(
                code_began=False, outcome_unknown_operation_ids=()
            ),
        )
        assert isinstance(command.data, FailRun)
        failures.append(
            run.model_copy(
                update={"phase": RunPhase.FAILED, "error": command.data.error}
            )
        )
    unavailable, ordinary = failures
    assert unavailable.error.category is ErrorCategory.SANDBOX_FAILED
    assert ordinary.error.category is not ErrorCategory.SANDBOX_FAILED
    assert unavailable.error.developer.summary != ordinary.error.developer.summary
    assert awaits_system_recovery(unavailable)
    assert not awaits_system_recovery(ordinary)
    assert not awaits_system_recovery(
        unavailable.model_copy(update={"system_recovery_restarts": 3})
    )


class _InboxProjection(NativeExecutionProjection):
    def context(self, *, state, step, filesystem, settings):
        return AgentViewContext(
            endpoint_authorities=state.communication.endpoint_authority_bindings(),
            viewer_endpoint_id=state.run(step.run_id).responsible_endpoint_id,
        )


class _ObservedExecutor:
    """Runtime port instrumentation; the supervisor owns every continuation."""

    def __init__(self, opened, owner, *, block=False):
        self.opened = opened
        self.owner = owner
        self.directives = []
        self.enablers = []
        self.completed = anyio.Event()
        self.started = anyio.Event()
        self.release = anyio.Event()
        if not block:
            self.release.set()

    async def execute(self, directive, *, execution_deadline):
        self.directives.append(directive)
        state = await self.opened.contexts.snapshot(self.owner)
        run = state.run(directive.run.invocation.run_id)
        self.enablers.append((run.transition_message_id, run.transitioned_at))
        self.started.set()
        await self.release.wait()
        value = python_value_ref("native-return")
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED, output=StepOutput(value=value)
            ),
            transition=RunReturn(value=value),
        )

    async def close(self):
        pass

    @asynccontextmanager
    async def runtime(self, *, activation, filesystem):
        async with PythonRuntimeActor.running(
            executor=self, mailbox_capacity=4, clock=lambda: OccurredAt(time())
        ) as actor:
            yield actor

    async def complete(self, run):
        self.completed.set()


async def _absent_retained_front(*, state, step_id):
    return None


async def _record_compression_decision(
    opened,
    owner,
    run_id,
    step_id,
    *,
    replay,
    observations="",
    retained_turns=(),
    characters_per_token=None,
    mailbox=None,
):
    state = await opened.contexts.snapshot(owner)
    step = state.step(step_id)
    snapshot = namespace_snapshot(
        observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        step_index=int(step.seq),
        retained=retained_turns,
        mailbox='{"text":"hello"}' if mailbox is None else mailbox,
    ).model_copy(
        update={
            "current_inbox_message_ids": step.inbox_message_ids,
            "observations_content": observations,
            "window_policy": AgentPromptWindowPolicy.for_recorded_window(
                step.retained_turn_window or RetainedTurnWindow.bounded(10),
                replay_retained_calls=replay,
            ),
        }
    )
    prompt = derive_step_prompt_record(snapshot, step_id=step_id)
    # A measured figure that agrees with the recorded prompt, so the running
    # characters-per-token ratio the planner folds is the stated one.
    input_tokens = (
        5
        if characters_per_token is None
        else -(-prompt.sizes.provider_messages.characters // characters_per_token)
    )
    retained = snapshot.model_dump(mode="json")
    operation_id = OperationId(
        derive_operation_id(
            step_id=str(step_id), operation_ordinal=DECISION_OPERATION_ORDINAL
        )
    )
    completion = ModelCompletion(
        content="Perform the recorded Step.",
        finish_reason="tool_calls",
        tool_calls=(
            ModelToolCall(
                call_id=f"call:{step_id}",
                name="execute_python",
                arguments={"code": f"value_{step.seq} = {step.seq}"},
            ),
        ),
        usage=UsageMetrics(
            input_tokens=input_tokens, output_tokens=2, total_tokens=input_tokens + 2
        ),
    )
    for suffix, name, payload in (
        (
            "request",
            RECORD_STEP_DECISION_REQUEST,
            RecordStepDecisionRequest(
                operation_id=operation_id,
                context_id=owner,
                run_id=run_id,
                origin=StepOperationOrigin(step_id=step_id),
                request=SyscallRequest(
                    name=SyscallName("model.infer"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={
                        "driver": state.run(run_id).driver.model_dump(mode="json"),
                        "parser_version": PARSER_VERSION,
                    },
                ),
                retained_input_sha256=digest_retained_input(retained),
                prompt=prompt,
                message_id=MessageId(f"{step_id}:decision-request"),
                occurred_at=OccurredAt(100 + 10 * int(step.seq)),
                deadline_at=None,
            ),
        ),
        (
            "started",
            RECORD_SYSCALL_EXECUTION_STARTED,
            RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=MessageId(f"{step_id}:decision-started"),
                occurred_at=OccurredAt(101 + 10 * int(step.seq)),
            ),
        ),
        (
            "succeeded",
            RECORD_SYSCALL_SUCCESS,
            RecordSyscallSuccess(
                operation_id=operation_id,
                result=SyscallResult(value=completion.model_dump(mode="json")),
                message_id=MessageId(f"{step_id}:decision-succeeded"),
                occurred_at=OccurredAt(102 + 10 * int(step.seq)),
            ),
        ),
    ):
        await opened.commands.submit(
            owner,
            Command(
                command_id=CommandId(f"{step_id}:{suffix}"), name=name, data=payload
            ),
            deadline=actor_test_deadline(),
        )


async def _prefix_report(observer, directive, *, replay, read_heavy=False):
    index = int(directive.step_index)
    floor = directive.window_policy.retained_turn_window().floor or 0
    await _record_compression_decision(
        observer.opened,
        observer.owner,
        directive.run.invocation.run_id,
        directive.step_id,
        replay=replay,
        observations=_READ_HEAVY_OBSERVATION if read_heavy else "",
        retained_turns=tuple(
            retained_turn(
                str(directive.run.invocation.run_id),
                prior,
                mailbox='{"text":"m"}',
                completion=None,
            ).model_copy(update={"observations_content": _READ_HEAVY_OBSERVATION})
            for prior in range(floor, index)
        )
        if read_heavy
        else (),
        characters_per_token=4 if read_heavy else None,
    )
    output = StepOutput(value=None)
    return StepExecutionReport(
        exit=StepCompletedExit(kind=StepExitKind.COMPLETED, output=output),
        transition=RunContinue(),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            runtime_context=runtime_context(
                context_id=observer.owner,
                run_id=directive.run.invocation.run_id,
                step_id=directive.step_id,
                step_index=index,
            ),
            canonical_code=f"print(chunks[{index}])\n"
            if read_heavy
            else f"value_{index} = {index}\n" * 10,
            execution_result=output,
            text_output=f"{index}\n" if read_heavy else f"value_{index} = {index}\n",
        ),
    )


class _PrefixPlanner:
    """Use ordinary planners for the scripted history and the observed successor."""

    def __init__(self, *, count, successor, read_heavy=False, compression=False):
        self.count = count
        self.successor = successor
        self.read_heavy = read_heavy
        self.compression = compression

    def plan(self, state, run, *, enabling_message_id, occurred_at):
        index = int(state.next_step_seq())
        if index < self.count:
            if self.read_heavy:
                planner = _planner(
                    bound=0 if index <= 3 else 10,
                    ceiling=2 if index <= 3 else 30,
                    maintenance=no_maintenance_continuation,
                )
            else:
                planner = _planner(
                    bound=0, ceiling=0, maintenance=no_maintenance_continuation
                )
            return planner.plan(
                state,
                run,
                enabling_message_id=enabling_message_id,
                occurred_at=occurred_at,
            )
        if self.compression and not any(
            frame.meta.name == RUN_COMPRESSION_REQUESTED for frame in state.inbox.frames
        ):
            return compression_request_continuation(
                run,
                plan=CodeHistoryCompactionPlan(
                    mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
                    source_characters=0,
                    source_step_range=CodeHistorySourceRange(
                        start_step_index=StepSeq(0),
                        end_step_index=StepSeq(
                            self.count - 3 if self.count == 5 else 0
                        ),
                    ),
                    keep_steps=2 if self.count == 5 else 0,
                ),
                enabling_message_id=enabling_message_id,
                occurred_at=occurred_at,
            )
        return self.successor.plan(
            state, run, enabling_message_id=enabling_message_id, occurred_at=occurred_at
        )


class _CompressionContinuationExecutor(_ObservedExecutor):
    def __init__(
        self,
        opened,
        owner,
        *,
        failed,
        result_text=_SHORTER_INDEX,
        prefix_count=0,
        historical_replay=True,
        read_heavy=False,
        failures_before_success=0,
    ):
        super().__init__(opened, owner)
        self.failed = failed
        self.result_text = result_text
        self.prefix_count = prefix_count
        self.historical_replay = historical_replay
        self.read_heavy = read_heavy
        self.failures_before_success = failures_before_success
        self._seen_compressions = 0

    async def execute(self, directive, *, execution_deadline):
        if int(directive.step_index) < self.prefix_count:
            return await _prefix_report(
                self,
                directive,
                replay=self.historical_replay,
                read_heavy=self.read_heavy,
            )
        if directive.mode is not StepMode.COMPRESSION:
            return await super().execute(
                directive, execution_deadline=execution_deadline
            )
        self.directives.append(directive)
        state = await self.opened.contexts.snapshot(self.owner)
        run = state.run(directive.run.invocation.run_id)
        self.enablers.append((run.transition_message_id, run.transitioned_at))
        source = directive.code_history_compaction
        await _record_compression_decision(
            self.opened,
            self.owner,
            run.invocation.run_id,
            directive.step_id,
            replay=directive.window_policy.replay_retained_calls,
            mailbox=(
                None
                if source is None
                else f"{source.source_text}\n{_COMPACTION_SOURCE_MARKER}"
            ),
        )
        self._seen_compressions += 1
        fail_this = self.failed or (
            self._seen_compressions <= self.failures_before_success
        )
        output = None if fail_this else StepOutput(value=None)
        return StepExecutionReport(
            exit=StepFailedExit(
                kind=StepExitKind.FAILED,
                error=StepError(
                    category=ErrorCategory.INPUT_VALIDATION,
                    developer=DeveloperDiagnostic(
                        summary="The compression assignment was invalid"
                    ),
                    agent_sentence="The compression assignment was invalid",
                    location="validate_compression",
                ),
            )
            if fail_this
            else StepCompletedExit(kind=StepExitKind.COMPLETED, output=output),
            transition=RunContinue(),
            execution=StepExecutionRecord(
                execution_ms=0.0,
                runtime_context=runtime_context(
                    context_id=self.owner,
                    run_id=run.invocation.run_id,
                    step_id=directive.step_id,
                    step_index=int(directive.step_index),
                ),
                canonical_code="compression_index = 'Steps 0-2 initialized values.'",
                execution_result=output,
                code_history_compaction_result=None if fail_this else self.result_text,
                text_output="",
            ),
        )


def _assert_compaction_source_stays_on_the_audit(state, directives) -> None:
    compressions = tuple(
        item for item in directives if item.mode is StepMode.COMPRESSION
    )
    assert compressions
    sources = tuple(item.code_history_compaction.source_text for item in compressions)
    assert len(set(sources)) == 1
    assert _COMPACTION_SOURCE_MARKER not in sources[0]
    ranges = tuple(
        (
            int(item.code_history_compaction.plan.source_step_range.start_step_index),
            int(item.code_history_compaction.plan.source_step_range.end_step_index),
        )
        for item in compressions
    )
    assert len(set(ranges)) == 1
    failures = tuple(
        item.code_history_compaction.previous_failure for item in compressions
    )
    assert failures[0] is None
    if len(failures) > 1:
        assert failures[1]
        assert set(failures[1:]) == {failures[1]}
        assert _COMPACTION_SOURCE_MARKER not in failures[1]
        assert sources[0] not in failures[1]
    run_id = compressions[0].run.invocation.run_id
    history = state.conversation.code_history
    turns = run_generation_turns(
        state, prior_steps=state.steps_of(run_id), history=history
    )
    assert all(
        _COMPACTION_SOURCE_MARKER
        not in render_generation_turn(turn, replays_calls=True)
        for turn in turns
    )
    compactable = retained_turns_compactable_source(
        turns, history=history, replays_calls=True
    )
    assert all(
        _COMPACTION_SOURCE_MARKER not in entry.rendered_text
        for entry in compactable.entries
    )
    rejected = True
    for directive in compressions:
        recorded = state.step_prompts.get(directive.step_id)
        assert recorded is not None
        mailbox = recorded.turn.mailbox_content
        assert _COMPACTION_SOURCE_MARKER in mailbox
        assert directive.code_history_compaction.source_text in mailbox
        ended = state.step(directive.step_id)
        matching = tuple(turn for turn in turns if turn.step_id == directive.step_id)
        if ended.terminal.kind is StepTerminalKind.FAILED:
            assert len(matching) == 1
            assert matching[0].mailbox_content == ended.terminal.error.agent_sentence
            assert _COMPACTION_SOURCE_MARKER not in matching[0].mailbox_content
            completion = matching[0].completion
            assert completion is not None
            assert completion.tool_calls[0].name == "execute_python"
        else:
            rejected = False
            assert matching == ()
    if rejected:
        assert history.compacted_text == ""
        assert history.compacted_until_step_index is None
        for step in state.steps_of(run_id):
            if step.mode is not StepMode.NORMAL:
                continue
            recorded = state.step_prompts.get(step.step_id)
            projected = next(
                (turn for turn in turns if turn.step_id == step.step_id), None
            )
            if recorded is None or projected is None:
                continue
            assert projected.mailbox_content == recorded.turn.mailbox_content


async def _run_compression_continuation(
    tmp_path,
    *,
    count,
    failed,
    replay,
    result_text=_SHORTER_INDEX,
    failures_before_success=0,
):
    async with native_external_runs(tmp_path) as opened:
        owner = await create_native_context(opened)
        await opened.conversation.dispatch_pending_context_conversation(owner)
        (run,) = (await opened.contexts.snapshot(owner)).runs
        run_id = run.invocation.run_id
        observer = _CompressionContinuationExecutor(
            opened,
            owner,
            failed=failed,
            result_text=result_text,
            prefix_count=count,
            historical_replay=replay,
            failures_before_success=failures_before_success,
        )
        planner = _PrefixPlanner(
            count=count,
            compression=True,
            successor=_planner(
                bound=0 if count == 5 else 10,
                ceiling=0 if count == 5 else 30,
                maintenance=no_maintenance_continuation,
            ),
        )
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            observer.runtime,
            observer.complete,
            owner=owner,
            configurations=opened.configurations,
            continuation_planner_factory=lambda *, context_id: planner,
            retained_front=_absent_retained_front,
            projection_factory=lambda *, run: _InboxProjection(),
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await observer.completed.wait()
        state = await opened.contexts.snapshot(owner)
        assert state.run(run_id).phase is RunPhase.SUCCEEDED, state.run(run_id).error
        if failed or result_text == _LONGER_INDEX:
            failed_rounds = 3
        elif failures_before_success:
            failed_rounds = failures_before_success + 1
        else:
            failed_rounds = 1
        assert tuple(item.mode for item in observer.directives) == (
            *((StepMode.COMPRESSION,) * failed_rounds),
            StepMode.NORMAL,
        )
        assert len(state.steps_of(run_id)) == count + failed_rounds + 1
        assert all(
            item.window_policy.replay_retained_calls for item in observer.directives
        )
        recorded = state.step_prompts.get(state.steps_of(run_id)[0].step_id)
        assert recorded is not None
        assert recorded.replay_retained_calls is replay
        _assert_compaction_source_stays_on_the_audit(state, observer.directives)
        return state, observer.directives


@pytest.mark.anyio
async def test_compacted_prefix_and_tail_continue_through_one_actual_dispatch(tmp_path):
    state, directives = await _run_compression_continuation(
        tmp_path, count=5, failed=False, replay=True
    )
    history = state.conversation.code_history
    assert history.compacted_until_step_index == StepSeq(2)
    assert history.compacted_text == "Steps 0-2 initialized values."
    assert tuple(entry.step_index for entry in history.raw_tail) == (3, 4)
    assert directives[-1].step_index == StepSeq(6)
    run_id = directives[-1].run.invocation.run_id
    turns = run_generation_turns(
        state, prior_steps=state.steps_of(run_id), history=history
    )
    assert tuple(turn.step_id for turn in turns) == tuple(
        step.step_id for step in state.steps_of(run_id)[:5]
    )


@pytest.mark.anyio
@pytest.mark.parametrize("historical_replay", (False, True))
async def test_failed_compression_report_reaches_the_normal_successors_call_result(
    tmp_path, historical_replay
):
    state, directives = await _run_compression_continuation(
        tmp_path, count=2, failed=True, replay=historical_replay
    )
    *retries, successor = directives
    failed = retries[-1]
    assert all(item.mode is StepMode.COMPRESSION for item in retries)
    assert len(retries) == 3
    assert retries[-1].code_history_compaction.previous_failure is not None
    ended = state.step(failed.step_id)
    assert ended.terminal.kind is StepTerminalKind.FAILED
    report_id = derive_step_report_message_id(ended.terminal_message_id)
    report = StepReport.model_validate(state.inbox.frame(report_id).payload)
    assert (
        report.context_id,
        report.run_id,
        report.step_id,
        report.index,
        report.mode,
    ) == (
        ended.context_id,
        ended.run_id,
        ended.step_id,
        ended.seq,
        StepMode.COMPRESSION,
    )
    assert report.error == ended.terminal.error
    delivery = state.inbox.delivery(failed.run.invocation.run_id, report_id)
    assert delivery.phase is RunInboxDeliveryPhase.CONSUMED
    assert report_id not in state.step(successor.step_id).inbox_message_ids
    assert successor.call_result is not None
    assert successor.call_result.step_index == failed.step_index
    assert successor.call_result.outcome is StepReportOutcome.FAILED
    assert successor.call_result.report == report
    matching_turns = tuple(
        turn for turn in successor.prior_turns if turn.step_id == failed.step_id
    )
    assert len(matching_turns) == 1
    completion = matching_turns[0].completion
    assert completion is not None
    assert completion.tool_calls[0].name == "execute_python"
    assert _COMPACTION_SOURCE_MARKER not in matching_turns[0].mailbox_content
    assert successor.step_index == failed.step_index + 1


@pytest.mark.anyio
async def test_one_failed_compression_then_success_keeps_the_planned_source(
    tmp_path,
):
    state, directives = await _run_compression_continuation(
        tmp_path,
        count=5,
        failed=False,
        replay=True,
        failures_before_success=1,
    )
    *compressions, successor = directives

    assert len(compressions) == 2
    assert state.step(compressions[0].step_id).terminal.kind is StepTerminalKind.FAILED
    assert (
        state.step(compressions[1].step_id).terminal.kind is StepTerminalKind.COMPLETED
    )
    assert successor.mode is StepMode.NORMAL
    assert state.conversation.code_history.compacted_text == _SHORTER_INDEX


_LONGER_INDEX = "Steps 0-2 printed values and initialized names. " * 80
_READ_HEAVY_OBSERVATION = "o" * 8_000
_READ_HEAVY_CONTEXT_WINDOW = 27_000
_NATIVE_MODEL_ID = "model"


@pytest.mark.anyio
async def test_a_compression_result_that_does_not_shorten_fails_its_own_step(
    tmp_path,
):
    state, directives = await _run_compression_continuation(
        tmp_path, count=2, failed=False, replay=True, result_text=_LONGER_INDEX
    )
    *retries, successor = directives
    compression = retries[-1]
    assert len(retries) == 3
    ended = state.step(compression.step_id)
    assert ended.terminal.kind is StepTerminalKind.FAILED
    assert ended.terminal.error is not None
    assert ended.terminal.error.location == "run.record_step_exit"
    history = state.conversation.code_history
    assert history.compacted_until_step_index is None
    assert history.compacted_text == ""
    assert successor.mode is StepMode.NORMAL
    assert successor.call_result is not None
    assert successor.call_result.step_index == compression.step_index
    assert successor.call_result.outcome is StepReportOutcome.FAILED


class _PriorReportExecutor(_ObservedExecutor):
    def __init__(self, opened, owner, *, failed, parked):
        super().__init__(opened, owner)
        self.failed = failed
        self.parked = parked
        self.prior_execution = None
        self.prior_error = None
        self.prior_step_id = None

    async def execute(self, directive, *, execution_deadline):
        if self.prior_step_id is not None:
            return await super().execute(
                directive, execution_deadline=execution_deadline
            )
        self.prior_step_id = directive.step_id
        self.prior_error = (
            StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Correct this failure"),
                agent_sentence="Correct this failure",
                location="<agent>:1",
            )
            if self.failed
            else None
        )
        output = None if self.failed else StepOutput(value=None)
        self.prior_execution = StepExecutionRecord(
            runtime_context=runtime_context(
                context_id=self.owner,
                run_id=directive.run.invocation.run_id,
                step_id=directive.step_id,
            ),
            canonical_code="await noop()",
            execution_result=output,
            text_output="waiting output\n",
            execution_ms=1309.99,
        )
        return StepExecutionReport(
            exit=StepFailedExit(kind=StepExitKind.FAILED, error=self.prior_error)
            if self.failed
            else StepCompletedExit(kind=StepExitKind.COMPLETED, output=output),
            execution=self.prior_execution,
            transition=RunWait(message_ids=()) if self.parked else RunContinue(),
        )


@pytest.mark.anyio
async def test_a_read_heavy_crossing_slides_long_outputs_out_instead_of_compacting(
    tmp_path,
):
    """Large retained prints cross the bound even when the replacement index is longer."""
    count, bound = 16, 10
    async with native_external_runs(tmp_path) as opened:
        owner = await create_native_context(opened)
        await opened.conversation.dispatch_pending_context_conversation(owner)
        (run,) = (await opened.contexts.snapshot(owner)).runs
        run_id = run.invocation.run_id
        observer = _CompressionContinuationExecutor(
            opened,
            owner,
            failed=False,
            result_text=_LONGER_INDEX,
            prefix_count=count,
            historical_replay=False,
            read_heavy=True,
        )
        planner = _PrefixPlanner(
            count=count,
            read_heavy=True,
            successor=_planner(
                bound=bound,
                ceiling=30,
                budget=_READ_HEAVY_CONTEXT_WINDOW,
                model_id=_NATIVE_MODEL_ID,
                maintenance=no_maintenance_continuation,
            ),
        )
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            observer.runtime,
            observer.complete,
            owner=owner,
            configurations=opened.configurations,
            continuation_planner_factory=lambda *, context_id: planner,
            retained_front=_absent_retained_front,
            projection_factory=lambda *, run: _InboxProjection(),
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await observer.completed.wait()
        state = await opened.contexts.snapshot(owner)
    run = state.run(run_id)
    assert run.phase is RunPhase.SUCCEEDED, run.error
    assert tuple(item.mode for item in observer.directives) == (StepMode.NORMAL,)
    admitted = state.step(observer.directives[0].step_id).retained_turn_window
    assert admitted is not None
    assert admitted.floor == count - bound
    assert state.conversation.context_budget_crossings == ()
    assert state.conversation.code_history.compacted_until_step_index is None


@pytest.mark.anyio
async def test_http_admitted_run_reaches_one_actual_step_with_its_canonical_clock(
    tmp_path,
):
    async with native_external_runs(tmp_path) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "loop-first"},
            json={
                "goal": "Native planner admission",
                "spec": {
                    "model_id": "model",
                    "mcp_servers": [],
                    "sandbox": "workspace-write",
                },
            },
        )
        assert response.status_code == 200, response.text
        owner = ContextId(response.json()["context_id"])
        await opened.conversation.dispatch_pending_context_conversation(owner)
        admitted = await opened.contexts.snapshot(owner)
        (run,) = admitted.runs
        run_id = run.invocation.run_id
        state = await opened.contexts.snapshot(owner)
        assert state.run(run_id).phase is RunPhase.QUEUED
        observer = _ObservedExecutor(opened, owner, block=True)
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            observer.runtime,
            observer.complete,
            owner=owner,
            configurations=opened.configurations,
            continuation_planner_factory=lambda *, context_id: _planner(),
            retained_front=_absent_retained_front,
            projection_factory=lambda *, run: _InboxProjection(),
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await observer.started.wait()
            await execution.start(owner)
            active = await opened.contexts.snapshot(owner)
            assert len(active.steps_of(run_id)) == 1
            assert active.active_step(run_id) is not None
            assert len(observer.directives) == 1
            observer.release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await observer.completed.wait()
        state = await opened.contexts.snapshot(owner)
        steps = state.steps_of(run_id)
        assert observer.directives, (state.run(run_id).error, steps[-1].terminal)
        assert len(steps) == len(observer.directives) == 1
        step = steps[0]
        assert step.context_id == owner and step.run_id == run_id
        assert step.attempt == AttemptOrdinal(1)
        assert step.retained_turn_window.bound == 10
        message_id, at = observer.enablers[0]
        message = await opened.contexts.message(owner, message_id)
        assert message.meta.id == message_id
        assert message.meta.at == at == step.started_at
        assert state.run(run_id).phase is RunPhase.SUCCEEDED


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failed", "parked"), ((True, False), (False, True), (False, False))
)
async def test_actual_loop_carries_the_prior_step_report_and_output_into_its_next_step(
    tmp_path, failed, parked
):
    async with native_external_runs(tmp_path) as opened:
        owner = await create_native_context(opened)
        await opened.conversation.dispatch_pending_context_conversation(owner)
        (run,) = (await opened.contexts.snapshot(owner)).runs
        run_id = run.invocation.run_id
        observer = _PriorReportExecutor(opened, owner, failed=failed, parked=parked)
        waiting = anyio.Event()

        async def complete_next(ended):
            if ended.phase is RunPhase.WAITING:
                waiting.set()
            else:
                observer.completed.set()

        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            observer.runtime,
            complete_next,
            owner=owner,
            configurations=opened.configurations,
            continuation_planner_factory=lambda *, context_id: _planner(),
            retained_front=_absent_retained_front,
            projection_factory=lambda *, run: _InboxProjection(),
        ) as execution:
            await execution.start(owner)
            if parked:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await waiting.wait()
                settled = await opened.contexts.snapshot(owner)
                assert settled.run(run_id).phase is RunPhase.WAITING
                (parked_report,) = tuple(
                    frame
                    for frame in settled.inbox.frames
                    if frame.meta.name == STEP_REPORT
                )
                assert parked_report.payload["text_output"] == "waiting output\n"
                await opened.commands.submit(
                    owner,
                    Command(
                        command_id=CommandId("wake-post"),
                        name=POST_MESSAGE,
                        data=PostCommunicationMessage(
                            channel_id=operator_channel_id(owner),
                            sender_endpoint_id=dashboard_endpoint_id(owner),
                            content=TextMessageContent(
                                kind=MessageContentKind.TEXT, text="Continue"
                            ),
                            attachments=(),
                            message_id=MessageId("external-wake"),
                            occurred_at=OccurredAt(30),
                            reply_to=None,
                            origin=None,
                        ),
                    ),
                    deadline=actor_test_deadline(),
                )
                await opened.conversation.dispatch_pending_context_conversation(owner)
                await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await observer.completed.wait()
        after = await opened.contexts.snapshot(owner)
        next_run_id = after.runs[-1].invocation.run_id
        assert (next_run_id != run_id) is parked
        steps = after.steps_of(next_run_id)
        assert len(steps) == (1 if parked else 2)
        next_step = steps[-1]
        prior = after.step(observer.prior_step_id)
        assert next_step.seq == prior.seq + 1
        assert len(observer.directives) == 1, (
            after.run(run_id).error,
            next_step.terminal,
        )
        assert next_step.attempt == prior.attempt
        assert next_step.retained_turn_window.bound == 10
        assert prior.execution == observer.prior_execution
        report_ids = tuple(
            frame.message_id
            for frame in after.inbox.frames
            if frame.meta.name == STEP_REPORT
        )
        assert len(report_ids) == 1
        assert report_ids[0] in next_step.inbox_message_ids
        if not parked:
            report = await opened.contexts.message(owner, report_ids[0])
            assert isinstance(report.data, StepReport)
            assert report.data.text_output == "waiting output\n"
            assert report.data.error == observer.prior_error
        message_id, at = observer.enablers[0]
        enabler = await opened.contexts.message(owner, message_id)
        assert enabler.meta.at == at == next_step.started_at
        if parked:
            assert MessageId("external-wake") in next_step.inbox_message_ids
            assert MessageId("external-wake") in next_step.wake_message_ids


def test_a_context_overflow_with_nothing_to_compact_records_and_evicts_a_turn():
    state = _with_special_last(
        _history(2, bound=2, ceiling=2), StepMode.NORMAL, failed=True
    )
    first, failed = state.steps
    prompt = namespace_snapshot(
        observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        mailbox='{"text":"step 1"}',
        retained=(
            retained_turn(str(failed.run_id), 0, mailbox="r" * 5000, completion=None),
        ),
    ).model_copy(update={"current_inbox_message_ids": failed.inbox_message_ids})
    operation = state.operations.decision_of(failed.step_id).model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.FAILED,
            "terminal_message_id": MessageId("overflow-operation-failed"),
            "terminal_at": OccurredAt(15),
            "error": SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode(ProviderErrorCode.CONTEXT_OVERFLOW.value),
                developer=DeveloperDiagnostic(summary="Provider context overflow"),
                agent_sentence="Provider context overflow",
                details={},
            ),
        }
    )
    state = state.model_copy(
        update={
            "operations": OperationState(
                operations=(state.operations.operations[0], operation)
            ),
            "step_prompts": StepPromptState(
                records=(
                    state.step_prompts.records[0],
                    derive_step_prompt_record(prompt, step_id=failed.step_id),
                )
            ),
        }
    )
    planner = _planner(bound=2, ceiling=2)
    crossing = _plan(state, planner)
    assert isinstance(crossing, RunContinuation)
    assert isinstance(crossing.command.data, RecordContextBudgetUnrelievable)
    recorded = state.model_copy(
        update={
            "conversation": state.conversation.model_copy(
                update={"context_budget_crossings": (crossing.command.data.crossing,)}
            )
        }
    )
    admission = _plan(recorded, planner)
    assert isinstance(admission, RunStepAdmission)
    assert admission.retained_turn_window == RetainedTurnWindow.jumping(
        bound=2, ceiling=2, floor=1
    )
    without_snapshot = state.model_copy(update={"step_prompts": StepPromptState()})
    unrecoverable = _plan(without_snapshot, planner)
    assert isinstance(unrecoverable, RunAdmissionFailure)
    assert unrecoverable.error.category is ErrorCategory.RESOURCE_EXHAUSTED


def test_a_budget_never_crossed_run_still_gets_maintenance_on_the_ceiling_alone():
    state = _history(11, bound=3, ceiling=10)
    continuation = _plan(state, _planner(bound=3, ceiling=10))
    assert isinstance(continuation, RunContinuation)
    request = continuation.command.data
    assert isinstance(request, RequestRunMaintenance)
    assert request.effective_interval_steps == 11
    assert tuple(int(ref.step_index) for ref in request.evidence_steps) == tuple(
        range(11)
    )
    assert state.conversation.latest_window.floor == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "source_context", (False, True), ids=("outside-context", "parent-context")
)
async def test_provisioning_is_idempotent_and_never_executes_until_its_own_run_is_admitted(
    tmp_path, source_context
):
    async with native_external_runs(tmp_path) as opened:
        parent = ContextId("personal")
        root = await opened.contexts.snapshot(parent)
        assert root.runs == () and root.steps == ()
        owner = ContextId("child")
        intent = ContextProvisioningIntent(
            context_id=owner,
            parent_context_id=parent,
            layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
            source_context_id=parent if source_context else None,
            operation_id=OperationId("child-provisioning"),
            title="Child",
            goal="Wait for a Run",
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=responsible_descriptor(parent),
        )
        ready = await opened.provisioning.create(intent)
        before = await opened.contexts.snapshot(owner)
        directory_before = opened.instance.state.contexts
        assert before.runs == () and before.steps == ()
        assert before.record.parent_context_id == parent
        assert await opened.provisioning.create(intent) == ready
        assert await opened.contexts.snapshot(owner) == before
        assert opened.instance.state.contexts == directory_before
        opening = await opened.contexts.read_command_receipt(
            owner,
            derive_downstream_command_id(ready.provisioning_message_id, OPEN_CONTEXT),
        )
        assert opening is not None
        facts = await opened.contexts.read_after(owner, LogPosition(0), limit=100)
        assert (
            tuple(message.meta.id for _, _, message in facts)
            == opening.receipt.message_ids
        )
        assert tuple(
            message.meta.id
            for _, _, message in facts
            if message.meta.name == CONTEXT_OPENED
        ) == (ready.opened_message_id,)
        assert facts[-1][2].meta.name == CONTEXT_OPENED
        assert before.communication.is_member(
            operator_channel_id(owner), context_endpoint_id(owner)
        )
        assert before.communication.is_member(
            operator_channel_id(owner), dashboard_endpoint_id(owner)
        )
        assert before.communication.is_member(
            parent_context_channel_id(owner, parent), context_endpoint_id(owner)
        )
        assert before.communication.is_member(
            parent_context_channel_id(owner, parent), context_endpoint_id(parent)
        )
        observer = _ObservedExecutor(opened, owner)
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            observer.runtime,
            observer.complete,
            owner=owner,
            configurations=opened.configurations,
            projection_factory=lambda *, run: _InboxProjection(),
            continuation_planner_factory=lambda *, context_id: _planner(),
        ) as execution:
            # Starting the scope with no admitted invocation cannot fabricate
            # an invocation, even though the child is fully provisioned.
            await execution.start(owner)
            assert observer.directives == []
            assert (await opened.contexts.snapshot(owner)).runs == ()
            lineage = await opened.configurations.lineage(owner)
            run_id = RunId("child-run")
            command = Command(
                command_id=CommandId("admit-child-run"),
                name=ADMIT_RUN,
                data=AdmitRun(
                    invocation=RunInvocation(
                        context_id=owner,
                        run_id=run_id,
                        operation_id=OperationId("admit-operation"),
                    ),
                    lineage=lineage,
                    configuration=opened.configurations.resolve_lineage(lineage),
                    responsible=responsible_descriptor(owner),
                    message_id=MessageId("child-admitted"),
                    occurred_at=OccurredAt(50),
                    source=_SOURCE,
                    system_recovery_ceiling=3,
                ),
            )
            await opened.commands.submit(owner, command, deadline=actor_test_deadline())
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await observer.completed.wait()
        after = await opened.contexts.snapshot(owner)
        assert len(after.runs) == len(after.steps) == len(observer.directives) == 1
        assert after.runs[0].invocation.run_id == run_id
        assert after.steps[0].run_id == run_id
        assert after.steps[0].seq == 0
        assert after.runs[0].phase is RunPhase.SUCCEEDED
        assert (await opened.contexts.snapshot(parent)) == root


def test_an_unopened_child_cannot_authorize_a_run_before_its_complete_opening():
    state = _history()
    owner = state.record.context_id
    record = state.record.model_copy(update={"opened_message_id": None})
    state = state.model_copy(
        update={
            "record": record,
            "runs": (),
            "steps": (),
            "operations": OperationState(),
            "step_prompts": StepPromptState(),
        }
    )
    lineage = ContextLineage(nodes=(record,))
    request = AdmitRun(
        invocation=RunInvocation(
            context_id=owner,
            run_id=RunId("premature-run"),
            operation_id=OperationId("premature"),
        ),
        lineage=lineage,
        configuration=resolve_context(lineage),
        responsible=responsible_descriptor(owner),
        message_id=MessageId("premature-admission"),
        occurred_at=OccurredAt(1),
        source=_SOURCE,
        system_recovery_ceiling=3,
    )
    definition = next(
        item
        for item in context_command_definitions(
            NATIVE_EXECUTION_CONFIG,
            message_definitions=_definitions(),
            skill_is_effective=no_effective_skills,
            delivery_policies=fixture_delivery_policy,
        )
        if item.name == ADMIT_RUN
    )
    assert not definition.authorizer(request, state)
    assert state.runs == () and state.steps == ()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "phase", (RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED)
)
async def test_terminal_run_emits_no_continuation(tmp_path, phase):
    async with native_active_run(tmp_path) as (opened, owner, run_id, step_id):
        if phase is RunPhase.CANCELLED:
            command = Command(
                command_id=CommandId("settle-terminal"),
                name=CANCEL_RUN,
                data=CancelRun(
                    context_id=owner,
                    run_id=run_id,
                    mode=CancellationMode.HARD,
                    message_id=MessageId("terminal"),
                    occurred_at=OccurredAt(20),
                    source=_SOURCE,
                ),
            )
        else:
            error = (
                StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="Terminal failure"),
                    agent_sentence="Terminal failure",
                    location="test",
                )
                if phase is RunPhase.FAILED
                else None
            )
            value = python_value_ref("terminal-value")
            command = Command(
                command_id=CommandId("settle-terminal"),
                name=RECORD_STEP_EXIT,
                data=RecordStepExit(
                    context_id=owner,
                    run_id=run_id,
                    step_id=step_id,
                    attempt=AttemptOrdinal(1),
                    terminal=StepTerminal(
                        kind=StepTerminalKind.ERROR
                        if error
                        else StepTerminalKind.COMPLETED,
                        output=None if error else StepOutput(value=value),
                        error=error,
                    ),
                    transition=RunFail(
                        error=RunFailure(
                            category=error.category,
                            developer=DeveloperDiagnostic(
                                summary=error.developer.summary
                            ),
                            agent_sentence=error.developer.summary,
                            exit_code=1,
                        ),
                        origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
                    )
                    if error
                    else RunReturn(value=value),
                    message_id=MessageId("terminal"),
                    occurred_at=OccurredAt(20),
                    source=_SOURCE,
                ),
            )
        await opened.commands.submit(owner, command, deadline=actor_test_deadline())
        before = await opened.contexts.snapshot(owner)
        assert before.run(run_id).phase is phase
        observer = _ObservedExecutor(opened, owner)
        async with build_native_execution_supervisor(
            opened.contexts,
            tmp_path,
            observer.runtime,
            observer.complete,
            owner=owner,
            configurations=opened.configurations,
        ) as execution:
            await execution.start(owner)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await observer.completed.wait()
        assert observer.directives == []
        assert await opened.contexts.snapshot(owner) == before
        assert (await opened.contexts.snapshot(owner)).active_step(run_id) is None


def test_execution_fact_alone_never_wakes_a_waiting_run():
    state = _waiting(_history(1))
    step = state.steps[0]
    execution = step.execution.model_copy(
        update={"text_output": "waiting output\n", "execution_ms": 1309.99}
    )
    message = _message(
        "raw-execution",
        STEP_EXIT_RECORDED,
        StepExitRecorded(
            context_id=state.record.context_id,
            run_id=step.run_id,
            step_id=step.step_id,
            attempt=step.attempt,
            terminal=step.terminal,
            execution=execution,
            transition=RunWait(message_ids=()),
            phase=RunPhase.WAITING,
        ),
    )
    assert not _definitions().has_presentation(STEP_EXIT_RECORDED)
    after = _project(state, message)
    assert after.inbox == state.inbox
    assert _wake_ids(after) == ()
