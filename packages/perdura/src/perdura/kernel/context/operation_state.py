"""The Context adapter for the canonical syscall and prompt authorities."""

from __future__ import annotations

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    CodeOperationOrigin,
    CodeRunOperationOrigin,
    EventOperationOrigin,
    OperationPhase,
    OperationState,
    StepOperationOrigin,
)
from perdura.abi.execution.web_transfer_admission import WebTransferAdmission
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.plugin.events import CodeActionSpec
from perdura.kernel.context.app_shell import (
    app_shell_request_matches,
    binding_for_app_origin,
)
from perdura.kernel.context.events.spawn import (
    SHELL_INVOCATION,
    reduce_spawn_operation,
    spawn_ends_subscription,
    spawn_is_claimable,
    spawn_request_matches,
    spawn_terminal_policy,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.step_prompt_record import definition_segment_digest
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import RecordSyscallRequest
from perdura.kernel.syscall.messages import (
    SpawnTerminalNotice,
    SyscallRequested,
    SyscallSettledInError,
    SyscallSucceeded,
    reduce_syscall_message,
    requested_prompt_definition,
    requested_step_prompt,
)
from perdura.kernel.syscall.step_decision_command import RecordStepDecisionRequest
from perdura.primitive.identities import ContextId, PluginName, RunId
from pydantic import BaseModel


def select_context_operations(state: BaseModel) -> OperationState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.operations.select"
    ).operations


def _spawn_notice(
    context: ContextState, operations: OperationState, message: Message
) -> SpawnTerminalNotice | None:
    data = message.data
    if not isinstance(data, (SyscallSucceeded, SyscallSettledInError)):
        return None
    operation = operations.require(data.operation_id)
    origin = operation.origin
    if (
        not isinstance(origin, EventOperationOrigin)
        or operation.request.name != SHELL_INVOCATION
    ):
        return None
    subscription = context.events.require(origin.subscription_id)
    _, hold, notify = spawn_terminal_policy(subscription, operation)
    if not notify:
        return None
    fired_at = subscription.active_spawn_fired_at
    if fired_at is None:
        raise ValueError("Spawn terminal has no admitted firing time")
    return SpawnTerminalNotice(
        context_id=operation.context_id,
        origin=origin,
        fired_at=fired_at,
        paused=hold,
        subscription_ended=spawn_ends_subscription(subscription),
    )


def enrich_spawn_terminals(
    state: BaseModel, operations: OperationState, batch: tuple[Message, ...]
) -> tuple[Message, ...]:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.operations.spawn_terminal"
    )
    return tuple(
        message
        if (notice := _spawn_notice(context, operations, message)) is None
        else message.model_copy(
            update={"data": message.data.model_copy(update={"spawn_notice": notice})}
        )
        for message in batch
    )


def reduce_context_operations(state: BaseModel, message: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.operations.reduce"
    )
    data = message.data
    if isinstance(data, SyscallRequested) and isinstance(
        data.origin, CodeRunOperationOrigin
    ):
        if not _code_run_transfer_source_is_live(
            context, data.context_id, data.origin, data.host_admission
        ):
            raise ValueError(
                "CodeRun download does not match its live source operation"
            )
    operations = reduce_syscall_message(context.operations, message)
    events, schedules = context.events, context.schedules
    if isinstance(message.data, (SyscallSucceeded, SyscallSettledInError)):
        if message.data.spawn_notice != _spawn_notice(context, operations, message):
            raise ValueError(
                "Spawn terminal input differs from its invocation and firing"
            )
    if isinstance(
        message.data, (SyscallRequested, SyscallSucceeded, SyscallSettledInError)
    ):
        events, schedules = reduce_spawn_operation(
            events, schedules, operations.require(message.data.operation_id)
        )
    history_blobs = context.history_blobs
    if (
        isinstance(message.data, SyscallSucceeded)
        and message.data.value_ref is not None
    ):
        blob = message.data.value_ref.blob
        if blob not in history_blobs:
            history_blobs = (*history_blobs, blob)
    prompt = requested_step_prompt(message)
    step_prompts = (
        context.step_prompts
        if prompt is None
        else context.step_prompts.recorded(prompt)
    )
    definition = requested_prompt_definition(message)
    prompt_definitions = context.prompt_definitions
    if definition is not None:
        digest = definition_segment_digest(definition)
        if digest is not None:
            prompt_definitions = prompt_definitions.recorded_if_absent(
                digest, definition
            )
    return context.model_copy(
        update={
            "operations": operations,
            "events": events,
            "schedules": schedules,
            "history_blobs": history_blobs,
            "step_prompts": step_prompts,
            "prompt_definitions": prompt_definitions,
        }
    )


def _code_run_transfer_source_is_live(
    state: ContextState,
    context_id: ContextId,
    origin: CodeRunOperationOrigin,
    admission: object,
) -> bool:
    if not isinstance(admission, WebTransferAdmission):
        return True
    source = state.operations.get(admission.source_operation_id)
    return (
        isinstance(source, NativeOperationRecord)
        and source.context_id == context_id
        and source.origin == origin
        and source.phase is OperationPhase.EXECUTING
        and source.request.name == "web.download"
        and source.host_admission is None
        and admission.goal_epoch == state.record.permission_goal_epoch
    )


def syscall_origin_is_active(
    command: RecordSyscallRequest | RecordStepDecisionRequest, state: BaseModel
) -> bool:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.operations.origin"
    )
    if command.context_id != context.record.context_id:
        return False
    origin = command.origin
    if isinstance(origin, AppPortOperationOrigin):
        return (
            isinstance(command, RecordSyscallRequest)
            and command.run_id is None
            and command.host_handle_source_operation_id is None
            and command.app_lineage is not None
            and command.app_lineage.nodes[-1] == context.record
            and binding_for_app_origin(command.app_lineage, origin) is not None
            and app_shell_request_matches(origin, command.operation_id, command.request)
            and not any(
                isinstance(record.origin, AppPortOperationOrigin)
                and record.origin.name == origin.name
                and record.outcome is None
                for record in context.operations.operations
            )
        )
    if isinstance(origin, EventOperationOrigin):
        subscription = context.events.get(origin.subscription_id)
        if subscription is None:
            return False
        if isinstance(subscription.subscription.action, CodeActionSpec):
            return subscription.subscription.owner_context_id == command.context_id
        return (
            isinstance(command, RecordSyscallRequest)
            and command.run_id is None
            and command.host_handle_source_operation_id is None
            and spawn_is_claimable(subscription, origin)
            and spawn_request_matches(
                subscription,
                command.context_id,
                origin,
                command.operation_id,
                command.request,
            )
        )
    if isinstance(origin, CodeRunOperationOrigin):
        claim = context.code_runs.running_claim(origin.claim_message_id)
        return (
            isinstance(command, RecordSyscallRequest)
            and command.run_id is None
            and claim is not None
            and claim.context_id == command.context_id
            and claim.claim_id == origin.claim_message_id
            and claim.goal_revision == context.code_runs.goal_revision.value
            and _code_run_transfer_source_is_live(
                context, command.context_id, origin, command.host_admission
            )
        )
    if isinstance(origin, CodeOperationOrigin):
        parent = context.operations.get(origin.code_operation_id)
        return (
            parent is not None
            and parent.context_id == command.context_id
            and parent.run_id == command.run_id
            and parent.phase is OperationPhase.EXECUTING
        )
    if not isinstance(origin, StepOperationOrigin):
        raise TypeError("Unregistered operation origin")
    if command.run_id is None:
        return False
    run = context.run(command.run_id)
    step = context.find_step(origin.step_id)
    return (
        step is not None
        and step.run_id == command.run_id
        and step.attempt == run.attempt
        and run.phase in {RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING}
        and step.terminal is None
        and context.active_step(command.run_id) == step
    )


def plugin_is_visible(name: PluginName, run_id: RunId, state: BaseModel) -> bool:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.operations.plugin"
    )
    run = context.run(run_id)
    return any(
        item.name == name and item.binding is not None
        for item in run.configuration.plugins
    )
