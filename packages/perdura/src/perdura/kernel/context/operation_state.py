"""The Context adapter for the canonical syscall and prompt authorities."""

from __future__ import annotations

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    CodeOperationOrigin,
    CodeRunOperationOrigin,
    OperationOrigin,
    OperationPhase,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
)
from perdura.abi.execution.web_transfer_admission import (
    WebTransferAdmission,
    WebTransferKind,
)
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    require_closed_frozen_model_instance,
)
from perdura.kernel.context.app_shell import (
    app_shell_request_matches,
    binding_for_app_origin,
)
from perdura.kernel.context.code_run_state import CodeRunState
from perdura.kernel.context.operation_source import calling_code
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.value_index import ResultBodyValue
from perdura.kernel.context.work.operations import WORK_CHANGES, operation_work_item_id
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.execution.grounded_write_gate import (
    merge_grounded_write_versions,
    operation_grounded_write_versions,
)
from perdura.kernel.execution.step_prompt_record import definition_segment_digest
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import RecordSyscallRequest
from perdura.kernel.syscall.messages import (
    SyscallRequested,
    SyscallSucceeded,
    reduce_syscall_message,
    requested_prompt_definition,
    requested_step_prompt,
)
from perdura.kernel.syscall.step_decision_command import RecordStepDecisionRequest
from perdura.primitive.identities import ContextId, OperationId, PluginName, RunId
from pydantic import BaseModel


def select_context_operations(state: BaseModel) -> OperationState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.operations.select"
    ).operations


def _record_live_work(
    context: ContextState, operation: OperationRecord
) -> CodeRunState:
    """Keep a successful Work call on its running CodeRun's current record."""

    code_runs = context.code_runs
    if (
        not isinstance(operation.origin, CodeRunOperationOrigin)
        or operation.request.name not in WORK_CHANGES
    ):
        return code_runs
    claim = code_runs.running_claim(operation.origin.claim_message_id)
    record = None if claim is None else code_runs.record(claim.code_run_id)
    if record is None:
        return code_runs
    owner = operation_work_item_id(operation)
    if (
        owner is None
        or owner in record.work_item_ids
        or owner not in context.work.items_by_id()
    ):
        return code_runs
    return code_runs.with_record(
        record.model_copy(update={"work_item_ids": (*record.work_item_ids, owner)})
    )


def settle_captured_files(
    context: ContextState,
    captures: CapturedFileOperations,
    *,
    context_id: ContextId,
    run_id: RunId | None,
    origin: OperationOrigin,
    anchor: MessageMeta,
) -> ContextState:
    """Commit the already completed captures and their observed byte versions."""
    operations = captures.settle(
        context.operations,
        context_id=context_id,
        run_id=run_id,
        origin=origin,
        anchor=anchor,
    )
    versions = merge_grounded_write_versions(
        context.grounded_write_versions,
        (
            version
            for capture in (*captures.writes, *captures.reads)
            for version in operation_grounded_write_versions(
                operations.require(capture.operation_id)
            )
        ),
    )
    return context.model_copy(
        update={
            "operations": operations,
            "grounded_write_versions": versions,
        }
    )


def reduce_context_operations(state: BaseModel, message: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.operations.reduce"
    )
    data = message.data
    if isinstance(data, SyscallRequested) and isinstance(
        data.origin, CodeRunOperationOrigin
    ):
        if not _code_run_handle_source_is_live(
            context,
            data.context_id,
            data.origin,
            data.host_admission,
            data.host_handle_source_operation_id,
        ):
            raise ValueError("CodeRun Handle does not match its live source operation")
    operations = reduce_syscall_message(context.operations, message)
    code_runs = (
        _record_live_work(context, operations.require(data.operation_id))
        if isinstance(data, SyscallSucceeded)
        else context.code_runs
    )
    grounded_versions = context.grounded_write_versions
    if isinstance(data, SyscallSucceeded):
        observed = operation_grounded_write_versions(
            operations.require(data.operation_id)
        )
        if observed:
            grounded_versions = merge_grounded_write_versions(
                grounded_versions, observed
            )
    value_index = (
        context.value_index.with_entries(
            (ResultBodyValue.of(message.data.value_ref.blob),)
        )
        if isinstance(message.data, SyscallSucceeded)
        and message.data.value_ref is not None
        else context.value_index
    )
    prompt = requested_step_prompt(message)
    step_prompts = (
        legacy_steps.step_prompts(context)
        if prompt is None
        else legacy_steps.step_prompts(context).recorded(prompt)
    )
    definition = requested_prompt_definition(message)
    prompt_definitions = legacy_steps.prompt_definitions(context)
    if definition is not None:
        digest = definition_segment_digest(definition)
        if digest is not None:
            prompt_definitions = prompt_definitions.recorded_if_absent(
                digest, definition
            )
    return context.model_copy(
        update={
            "operations": operations,
            "code_runs": code_runs,
            "grounded_write_versions": grounded_versions,
            "value_index": value_index,
            "step_prompts": step_prompts,
            "prompt_definitions": prompt_definitions,
        }
    )


def _code_run_handle_source_is_live(
    state: ContextState,
    context_id: ContextId,
    origin: CodeRunOperationOrigin,
    admission: object,
    handle_source_operation_id: OperationId | None,
) -> bool:
    """The call that starts a Handle is this CodeRun's own and is executing."""

    if handle_source_operation_id is None:
        return not isinstance(admission, WebTransferAdmission)
    source = state.operations.get(handle_source_operation_id)
    if not (
        isinstance(source, NativeOperationRecord)
        and source.context_id == context_id
        and source.origin == origin
        and source.phase is OperationPhase.EXECUTING
        and source.host_handle_source_operation_id is None
    ):
        return False
    if not isinstance(admission, WebTransferAdmission):
        return True
    return (
        admission.source_operation_id == handle_source_operation_id
        and source.request.name
        == (
            "web.download"
            if admission.transfer_kind is WebTransferKind.DOWNLOAD
            else "web.request_start"
        )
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
    if isinstance(origin, CodeRunOperationOrigin):
        if not isinstance(command, RecordSyscallRequest):
            return False
        # A call approved after its code ended still executes, and so may start
        # its Handle: the command or the helper that it stands for.
        starter = (
            None
            if command.host_handle_source_operation_id is None
            else context.operations.get(command.host_handle_source_operation_id)
        )
        claim = context.code_runs.running_claim(origin.claim_message_id) or (
            None if starter is None else calling_code(context, starter)
        )
        is_current = (
            claim is not None
            and claim.context_id == command.context_id
            and claim.claim_id == origin.claim_message_id
            and claim.goal_revision == context.code_runs.goal_revision.value
        )
        # A transfer rests on its executing call alone, which the check below
        # requires.
        starts_a_transfer = (
            command.host_handle_source_operation_id is not None
            and isinstance(command.host_admission, WebTransferAdmission)
        )
        return (
            command.run_id is None
            and (is_current or starts_a_transfer)
            and _code_run_handle_source_is_live(
                context,
                command.context_id,
                origin,
                command.host_admission,
                command.host_handle_source_operation_id,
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
    run = run_by_id(context, command.run_id)
    step = legacy_steps.find_step(context, origin.step_id)
    return (
        step is not None
        and step.run_id == command.run_id
        and step.attempt == run.attempt
        and run.phase in {RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING}
        and step.terminal is None
        and legacy_steps.active_step(context, command.run_id) == step
    )


def plugin_is_visible(name: PluginName, run_id: RunId, state: BaseModel) -> bool:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.operations.plugin"
    )
    run = run_by_id(context, run_id)
    return any(
        item.name == name and item.binding is not None
        for item in run.configuration.plugins
    )
