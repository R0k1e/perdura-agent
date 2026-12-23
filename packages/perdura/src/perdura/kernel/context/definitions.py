"""Native Context Commands and Messages on the shared canonical registries."""

from __future__ import annotations

from functools import partial

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import OperationAuthorizationState, OperationPhase
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.plugin.channel import OperationCommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.context_opening import opening_communication_facts
from perdura.kernel.communication.definitions import (
    CommunicationDecisionDependencies,
    communication_command_definitions,
    communication_message_definitions,
)
from perdura.kernel.communication.history_import_commands import IMPORT_CHANNEL_HISTORY
from perdura.kernel.communication.interaction_commands import (
    interaction_command_definitions,
    interaction_message_definitions,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    InteractionRequestContent,
    MessageAddressing,
)
from perdura.kernel.communication.policy import (
    plan_provider_deliveries,
    validate_registered_context_resources,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.admission import admit_run, validate_admission
from perdura.kernel.context.aggregate_reduction import (
    reduce_context_event,
    reduce_context_observation,
    reduce_context_schedule,
    reduce_context_work,
    select_context_events,
    select_context_schedules,
    select_context_work,
)
from perdura.kernel.context.carried_steps import (
    carried_steps_command_definition,
    carried_steps_message_definition,
)
from perdura.kernel.context.change import context_changed_message_definition
from perdura.kernel.context.code_run_definitions import (
    code_run_command_definitions,
    code_run_message_definitions,
)
from perdura.kernel.context.commands import (
    AdmitConversationInference,
    AdmitConversationRun,
    AdmitInference,
    AdmitRun,
    AssignConversationInput,
    ContextCommandRefused,
    OpenContext,
)
from perdura.kernel.context.communication import (
    reduce_context_communication,
    reduce_context_delivery,
    select_context_delivery,
)
from perdura.kernel.context.context_editing import (
    context_editing_command_definitions,
    context_editing_message_definitions,
)
from perdura.kernel.context.control import (
    context_control_commands,
    context_control_messages,
)
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.conversation_projection import (
    conversation_candidate_runs,
    conversation_origin_can_be_admitted,
)
from perdura.kernel.context.creation import (
    context_creation_commands,
    context_creation_messages,
)
from perdura.kernel.context.delegation import (
    delegation_command_definitions,
    delegation_message_definitions,
)
from perdura.kernel.context.events.definitions import (
    EventCommandDependencies,
    event_command_definitions,
    event_message_definitions,
)
from perdura.kernel.context.export_commands import (
    export_command_definitions,
    export_message_definitions,
)
from perdura.kernel.context.inference_admission import (
    INFERENCE_ADMITTED,
    admitted_inference_fact,
    inference_admission_message_definition,
    inference_admission_message_id,
    inference_termination_command_definition,
    inference_termination_message_definition,
    native_admission_fact,
)
from perdura.kernel.context.inference_prompt_record import (
    inference_prompt_command_definition,
    inference_prompt_message_definition,
)
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.context.lifecycle_commands import (
    lifecycle_command_definitions,
    lifecycle_message_definitions,
)
from perdura.kernel.context.maintenance_history import (
    maintained_history_message,
)
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    context_message_version,
)
from perdura.kernel.context.messages import (
    CONTEXT_OPENED,
    CONVERSATION_INPUT_ASSIGNED,
    RUN_ADMITTED,
    ContextOpened,
    ConversationInputAssigned,
    RunAdmitted,
    reduce_context_message,
)
from perdura.kernel.context.metadata_commands import (
    metadata_command_definitions,
    metadata_message_definitions,
)
from perdura.kernel.context.operation_source import (
    validate_live_operation_permission_origin,
)
from perdura.kernel.context.operation_state import (
    plugin_is_visible,
    reduce_context_operations,
    select_context_operations,
    syscall_origin_is_active,
)
from perdura.kernel.context.plugin_commands import (
    plugin_command_definitions,
    plugin_message_definitions,
)
from perdura.kernel.context.received_message import (
    received_message_commands,
    received_message_definitions,
)
from perdura.kernel.context.reduced_message import finish_context_message
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.result_delivered import (
    result_delivered_command_definition,
    result_delivered_message_definition,
)
from perdura.kernel.context.routing import (
    routing_command_definitions,
    routing_message_definitions,
    subscription_claim_command_definitions,
)
from perdura.kernel.context.scheduling.definitions import (
    schedule_command_definitions,
    schedule_message_definitions,
)
from perdura.kernel.context.security_commands import (
    security_command_definitions,
    security_message_definitions,
)
from perdura.kernel.context.settings_commands import (
    settings_command_definitions,
    settings_message_definitions,
)
from perdura.kernel.context.skill.commands import (
    ACTIVATE_RUN_SKILL,
    RUN_SKILL_ACTIVATED,
    ActivateRunSkill,
    SkillAvailability,
    inference_skill_command_definitions,
    inference_skill_message_definitions,
    skill_command_definitions,
    skill_message_definitions,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.value_commands import (
    value_command_definitions,
    value_message_definitions,
)
from perdura.kernel.context.work.definitions import (
    WorkCommandDependencies,
    work_command_definitions,
    work_message_definitions,
)
from perdura.kernel.context.work.publication_commands import (
    publication_message_definitions,
)
from perdura.kernel.context.workspace_grants import (
    workspace_grant_command_definitions,
    workspace_grant_message_definitions,
)
from perdura.kernel.context.workspace_handoff import workspace_handoff_message
from perdura.kernel.delivery.definitions import (
    DeliveryCommandDependencies,
    DeliveryPolicyResolver,
    delivery_command_definitions,
    delivery_message_definitions,
)
from perdura.kernel.execution.file_shown_messages import file_shown_command_definitions
from perdura.kernel.execution.observation_shown_messages import (
    observation_shown_command_definitions,
    observation_shown_message_definition,
)
from perdura.kernel.execution.opening_brief import run_opening_brief_message_definition
from perdura.kernel.execution.skill import ExecutionSkillPin
from perdura.kernel.execution.step_check_receipt import (
    step_check_receipt_message_definition,
)
from perdura.kernel.execution.step_report import step_report_message_definition
from perdura.kernel.execution.step_write_receipt import (
    step_write_receipt_message_definition,
)
from perdura.kernel.inbox.entries import inbox_entry
from perdura.kernel.inbox.inputs import conversation_input
from perdura.kernel.inbox.retained import retained_run_consumed
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id, run_for_operation, run_position
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.messaging.message_log import MessageLog
from perdura.kernel.operation.handle_ready import handle_ready_message_definition
from perdura.kernel.resource.definitions import resource_message_definitions
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.kernel.run.context_budget_unrelievable import (
    context_budget_unrelievable_command_definitions,
    context_budget_unrelievable_message_definitions,
)
from perdura.kernel.run.definitions import (
    run_command_definitions,
    run_message_definitions,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.kernel.run.naming_commands import (
    run_naming_message_definitions,
)
from perdura.kernel.run.runtime_projection import explicit_run_security
from perdura.kernel.run.special_requests import (
    special_run_command_definitions,
    special_run_message_definitions,
)
from perdura.kernel.syscall.definitions import (
    SyscallCommandDependencies,
    syscall_command_definitions,
    syscall_message_definitions,
)
from perdura.primitive.identities import (
    CommandName,
    LogPosition,
    MessageId,
    SchemaVersion,
)
from pydantic import BaseModel

OPEN_CONTEXT = CommandName("context.open")
ADMIT_RUN = CommandName("context.admit_run")
ADMIT_INFERENCE = CommandName("context.admit_inference")
ADMIT_CONVERSATION_INFERENCE = CommandName("context.admit_conversation_inference")
ASSIGN_CONVERSATION_INPUT = CommandName("context.assign_conversation_input")
ADMIT_CONVERSATION_RUN = CommandName("context.admit_conversation_run")


def _authorize_open(data: BaseModel, state: BaseModel) -> bool:
    request = require_closed_frozen_model_instance(
        data, model_type=OpenContext, location="context.open.input"
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.open.state"
    )
    return (
        request.context_id == context.record.context_id
        and request.provisioning_message_id == context.record.provisioning_message_id
        and context.record.opened_message_id is None
    )


def _decide_open(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    del resolved
    request = require_closed_frozen_model_instance(
        data, model_type=OpenContext, location="context.open.input"
    )
    current = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.open.state"
    )
    if request.initial_responsible.context_id != request.context_id:
        raise ContextCommandRefused(
            "Initial responsible endpoint belongs to another Context"
        )
    if (request.parent_endpoint is None) != (current.record.parent_context_id is None):
        raise ContextCommandRefused(
            "Parent communication descriptor is required exactly for a child Context"
        )
    if (
        request.parent_endpoint is not None
        and request.parent_endpoint.context_id != current.record.parent_context_id
    ):
        raise ContextCommandRefused(
            "Parent communication descriptor names another Context"
        )
    communication = opening_communication_facts(
        responsible=request.initial_responsible,
        parent_endpoint=request.parent_endpoint,
        opening_message_id=request.message_id,
        occurred_at=request.occurred_at,
        communication=current.communication,
    )
    return (
        *communication,
        Message(
            meta=MessageMeta(
                id=request.message_id,
                name=CONTEXT_OPENED,
                at=request.occurred_at,
                source=request.source,
            ),
            data=ContextOpened(
                context_id=request.context_id,
                provisioning_message_id=request.provisioning_message_id,
                responsible_endpoint_id=context_endpoint_id(request.context_id),
            ),
        ),
    )


def _authorize_run(data: BaseModel, state: BaseModel) -> bool:
    request = require_closed_frozen_model_instance(
        data,
        model_type=AdmitInference if isinstance(data, AdmitInference) else AdmitRun,
        location="context.admit_run.input",
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.admit_run.state"
    )
    return (
        request.invocation.context_id == context.record.context_id
        and context.record.opened_message_id is not None
    )


def _continued_skills(context: ContextState) -> tuple[InitialRunSkill, ...]:
    if context.code_runs.admissions:
        pins = context.code_runs.admissions[-1].effective_skills
    elif legacy_runs.retained_runs(context):
        pins = legacy_runs.retained_runs(context)[-1].execution_skills
    else:
        return context.record.creation_skills
    return tuple(
        InitialRunSkill(plugin_name=pin.plugin_name, name=pin.name) for pin in pins
    )


def _inference_skills(
    selections: tuple[InitialRunSkill, ...],
    configuration: ResolvedContext,
    skill_is_effective: SkillAvailability,
    message_id: MessageId,
) -> tuple[ExecutionSkillPin, ...]:
    return tuple(
        ExecutionSkillPin(
            plugin_name=item.plugin_name,
            name=item.name,
            activation_message_id=message_id,
        )
        for item in sorted(selections, key=lambda selected: selected.name)
        if skill_is_effective(configuration, item.plugin_name, item.name)
    )


def _decide_inference(
    data: BaseModel, state: BaseModel, *, skill_is_effective: SkillAvailability
) -> tuple[Message, ...]:
    request = require_closed_frozen_model_instance(
        data, model_type=AdmitInference, location="context.admit_inference.input"
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.admit_inference.state"
    )
    if request.invocation.communication_origin is not None:
        raise ContextCommandRefused(
            "Conversation input requires atomic conversation admission"
        )
    if context.code_runs.active_inference() is not None:
        raise ContextCommandRefused("A Context already owns an active Inference")
    try:
        endpoint = validate_admission(
            context,
            request.invocation,
            request.lineage,
            configuration=request.configuration,
            responsible=request.responsible,
        )
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error
    claimed = request.additional_input_ids
    if len(set(claimed)) != len(claimed) or any(
        input_id == request.invocation.wake_message_id
        or inbox_entry(context, input_id) is None
        or retained_run_consumed(context, input_id)
        for input_id in claimed
    ):
        raise ContextCommandRefused(
            "An inference claims only distinct pending inputs beside its wake"
        )
    return (
        native_admission_fact(
            context,
            invocation=request.invocation,
            configuration=request.configuration,
            model_id=request.responsible.driver.model_id
            or request.configuration.settings.default_model_id,
            endpoint_id=endpoint,
            skills=_inference_skills(
                _continued_skills(context),
                request.configuration,
                skill_is_effective,
                request.message_id,
            ),
            additional_input_ids=claimed,
            message_id=request.message_id,
            occurred_at=request.occurred_at,
            source=request.source,
        ),
    )


def _decide_run(
    data: BaseModel,
    state: BaseModel,
    resolved: BaseModel | None = None,
    *,
    skill_activation: CommandDefinition,
    skill_is_effective: SkillAvailability,
    message_definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[Message, ...]:
    del resolved
    request = require_closed_frozen_model_instance(
        data, model_type=AdmitRun, location="context.admit_run.input"
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.admit_run.state"
    )
    if request.invocation.communication_origin is not None:
        raise ContextCommandRefused(
            "Conversation input requires atomic conversation admission"
        )
    try:
        admitted = admit_run(
            context,
            request.invocation,
            request.lineage,
            configuration=request.configuration,
            responsible=request.responsible,
            system_recovery_ceiling=request.system_recovery_ceiling,
        )
        if admitted is context:
            raise ValueError(
                "Run admission is already committed; reuse its source Command identity"
            )
    except ContextCommandRefused:
        raise
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error
    messages = (
        Message(
            meta=MessageMeta(
                id=request.message_id,
                name=RUN_ADMITTED,
                at=request.occurred_at,
                source=request.source,
            ),
            data=RunAdmitted(run=legacy_runs.retained_runs(admitted)[-1]),
        ),
    )
    current: BaseModel = admitted
    authority = admitted_inference_fact(
        admitted,
        legacy_runs.retained_runs(admitted)[-1],
        run_admission_id=request.message_id,
        occurred_at=request.occurred_at,
        source=request.source,
    )
    for fact in authority:
        current = message_definitions.resolve_current(fact.meta.name).reducer(
            current, fact
        )
    messages = (*messages, *authority)
    for index, selection in enumerate(_continued_skills(context)):
        if not skill_is_effective(
            legacy_runs.retained_runs(admitted)[-1].configuration,
            selection.plugin_name,
            selection.name,
        ):
            continue
        activation = ActivateRunSkill(
            context_id=request.invocation.context_id,
            run_id=request.invocation.run_id,
            plugin_name=selection.plugin_name,
            name=selection.name,
            message_id=_initial_skill_message_id(request.message_id, index),
            occurred_at=request.occurred_at,
            source=request.source,
        )
        if not skill_activation.authorizer(activation, current):
            raise ContextCommandRefused("Creation Skill activation is not authorized")
        additions = skill_activation.decision(activation, current)
        for fact in additions:
            current = message_definitions.resolve_current(fact.meta.name).reducer(
                current, fact
            )
        messages = (*messages, *additions)
    return messages


def _authorize_conversation(data: BaseModel, state: BaseModel) -> bool:
    request = require_closed_frozen_model_instance(
        data,
        model_type=AdmitConversationInference
        if isinstance(data, AdmitConversationInference)
        else AdmitConversationRun,
        location="conversation.admit",
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="conversation.state"
    )
    return (
        request.invocation.context_id == context.record.context_id
        and context.record.lifecycle is ContextLifecycle.OPEN
    )


def _initial_skill_message_id(admission_message_id: MessageId, index: int) -> MessageId:
    return MessageId(
        derive_intent_digest(
            "context.run.initial_skill", str(admission_message_id), str(index)
        )
    )


def _initial_input_assignment_message_id(
    admission_message_id: MessageId, index: int
) -> MessageId:
    return MessageId(
        derive_intent_digest(
            "context.run.initial_input_assignment",
            str(admission_message_id),
            str(index),
        )
    )


def _waiting_input_assignment_message_id(
    admission_message_id: MessageId, input_message_id: MessageId
) -> MessageId:
    return MessageId(
        derive_intent_digest(
            "context.run.waiting_input_assignment",
            str(admission_message_id),
            str(input_message_id),
        )
    )


async def _resolve_conversation_message_ids(
    data: BaseModel, message_log: MessageLog
) -> None:
    request = require_closed_frozen_model_instance(
        data,
        model_type=AdmitConversationInference
        if isinstance(data, AdmitConversationInference)
        else AdmitConversationRun,
        location="conversation.message_ids",
    )
    identities = [request.message_id]
    if isinstance(request, AdmitConversationRun):
        identities.append(inference_admission_message_id(request.message_id))
    if request.imported_history is not None:
        identities.extend(request.imported_history.fact_message_ids)
    if request.instruction is not None:
        identities.append(request.instruction.message_id)
    identities.extend(item.message_id for item in request.additional_inputs)
    if isinstance(request, AdmitConversationRun):
        identities.extend(
            _initial_skill_message_id(request.message_id, index)
            for index in range(len(request.initial_skills))
        )
        identities.extend(
            _initial_input_assignment_message_id(request.message_id, index)
            for index in range(len(request.additional_inputs))
        )
    if await message_log.get_many(tuple(identities)):
        raise ContextCommandRefused(
            "Conversation admission Message identity is already committed"
        )


def _decide_conversation(
    data: BaseModel,
    state: BaseModel,
    resolved: BaseModel | None = None,
    *,
    skill_activation: CommandDefinition,
    skill_is_effective: SkillAvailability,
    post_input: CommandDefinition,
    import_history: CommandDefinition,
    assign_input: CommandDefinition,
    message_definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[Message, ...]:
    del resolved
    request = require_closed_frozen_model_instance(
        data,
        model_type=AdmitConversationInference
        if isinstance(data, AdmitConversationInference)
        else AdmitConversationRun,
        location="conversation.admit",
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="conversation.state"
    )
    starting_position = int(context.log_position)
    messages: list[Message] = []
    seen_ids: set[MessageId] = set()
    current: BaseModel = context

    def append(facts: tuple[Message, ...]) -> None:
        nonlocal current
        for fact in facts:
            if fact.meta.id in seen_ids:
                raise ContextCommandRefused(
                    "Conversation bootstrap contains colliding Message identities"
                )
            seen_ids.add(fact.meta.id)
            definition = message_definitions.resolve_current(fact.meta.name)
            reduced = definition.reducer(current, fact)
            current = finish_context_message(
                reduced,
                position=LogPosition(starting_position + len(messages) + 1),
                schema_version=definition.schema_version,
                message=fact,
                definitions=message_definitions,
            )
            messages.append(fact)

    def decide(definition: CommandDefinition, data: BaseModel) -> None:
        try:
            if not definition.authorizer(data, current):
                raise ValueError("Conversation bootstrap input is not authorized")
            append(definition.decision(data, current))
        except (ValueError, LookupError) as error:
            raise ContextCommandRefused(str(error)) from error

    origin = request.invocation.communication_origin
    if request.instruction is None:
        if request.imported_history is not None or request.additional_inputs:
            raise ContextCommandRefused(
                "Conversation bootstrap requires its directed instruction"
            )
    else:
        instruction = request.instruction
        if origin is None or (instruction.channel_id, instruction.message_id) != (
            origin.channel_id,
            origin.message_id,
        ):
            raise ContextCommandRefused(
                "Conversation instruction must match the actual admission origin"
            )
        for item in (instruction, *request.additional_inputs):
            if (
                item.channel_id != origin.channel_id
                or item.addressing is not MessageAddressing.DIRECTED
            ):
                raise ContextCommandRefused(
                    "Initial conversation inputs require the instruction's channel and directed addressing"
                )
        if request.imported_history is not None:
            if request.imported_history.channel_id != origin.channel_id:
                raise ContextCommandRefused(
                    "Imported history requires the instruction's channel"
                )
            decide(import_history, request.imported_history)
        decide(post_input, instruction)
        for item in request.additional_inputs:
            decide(post_input, item)
    context = require_closed_frozen_model_instance(
        current, model_type=ContextState, location="conversation.bootstrap.state"
    )
    pending = next(
        (
            item
            for item in context.conversation_inputs
            if origin is not None
            and item.source_message_id == origin.message_id
            and item.source_context_id == origin.source_context_id
            and item.channel_id == origin.channel_id
        ),
        None,
    )
    if pending is None or not pending.unowned:
        raise ContextCommandRefused("Conversation input is absent or already assigned")
    if origin is not None and not conversation_origin_can_be_admitted(
        context, origin, request.invocation.wake_message_id
    ):
        raise ContextCommandRefused(
            "Conversation origin already admitted its receiving Run"
        )
    posted = context.communication.posted_message(pending.source_message_id)
    if conversation_candidate_runs(context, posted):
        raise ContextCommandRefused("Conversation input has an existing candidate Run")
    endpoint_id = context.record.responsible_endpoint_id
    if (
        endpoint_id is None
        or context.communication.endpoint(endpoint_id).endpoint.descriptor
        != request.responsible
    ):
        raise ContextCommandRefused(
            "Conversation admission requires the actual responsible endpoint"
        )
    leaf = request.configuration.lineage[-1]
    if (
        leaf.context_id != context.record.context_id
        or leaf.revision != context.record.revision
    ):
        raise ContextCommandRefused("Conversation configuration is stale")
    if (
        run_for_operation(context, request.invocation.operation_id) is not None
        or context.code_runs.inference_admission(request.invocation.operation_id)
        is not None
        or (
            isinstance(request, AdmitConversationRun)
            and run_position(context, request.invocation.run_id) is not None
        )
    ):
        raise ContextCommandRefused(
            "Conversation execution identity is already admitted"
        )
    if isinstance(request, AdmitConversationInference):
        if context.code_runs.active_inference() is not None:
            raise ContextCommandRefused("A Context already owns an active Inference")
        selections = request.initial_skills or _continued_skills(context)
        claimed = request.claimed_input_ids
        if len(set(claimed)) != len(claimed) or any(
            input_id == pending.message_id
            or inbox_entry(context, input_id) is None
            or retained_run_consumed(context, input_id)
            or (entry := conversation_input(context, input_id)) is None
            or not entry.unowned
            for input_id in claimed
        ):
            raise ContextCommandRefused(
                "An inference claims only distinct pending inputs beside its wake"
            )
        append(
            (
                native_admission_fact(
                    context,
                    invocation=request.invocation,
                    configuration=request.configuration,
                    model_id=request.responsible.driver.model_id
                    or request.configuration.settings.default_model_id,
                    endpoint_id=endpoint_id,
                    skills=_inference_skills(
                        selections,
                        request.configuration,
                        skill_is_effective,
                        request.message_id,
                    ),
                    additional_input_ids=(
                        *(item.message_id for item in request.additional_inputs),
                        *claimed,
                    ),
                    message_id=request.message_id,
                    occurred_at=request.occurred_at,
                    source=request.source,
                ),
            )
        )
        return tuple(messages)
    run = RunRecord(
        permission_goal_epoch=context.record.permission_goal_epoch,
        request_flags=explicit_run_security(request.configuration),
        system_recovery_ceiling=request.system_recovery_ceiling,
        invocation=request.invocation,
        configuration=request.configuration,
        responsible_endpoint_id=endpoint_id,
        driver=request.responsible.driver,
    )
    append(
        (
            Message(
                meta=MessageMeta(
                    id=request.message_id,
                    name=RUN_ADMITTED,
                    at=request.occurred_at,
                    source=request.source,
                ),
                data=RunAdmitted(run=run),
            ),
        )
    )

    admitted = require_closed_frozen_model_instance(
        current, model_type=ContextState, location="conversation.inference_admission"
    )
    append(
        admitted_inference_fact(
            admitted,
            run_by_id(admitted, request.invocation.run_id),
            run_admission_id=request.message_id,
            occurred_at=request.occurred_at,
            source=request.source,
        )
    )

    if origin is None:
        raise ValueError("Conversation admission requires its origin")

    selections = request.initial_skills or _continued_skills(context)
    for index, selection in enumerate(selections):
        admitted_state = require_closed_frozen_model_instance(
            current, model_type=ContextState, location="conversation.skills"
        )
        if not request.initial_skills and not skill_is_effective(
            run_by_id(admitted_state, request.invocation.run_id).configuration,
            selection.plugin_name,
            selection.name,
        ):
            continue
        activation = ActivateRunSkill(
            context_id=request.invocation.context_id,
            run_id=request.invocation.run_id,
            plugin_name=selection.plugin_name,
            name=selection.name,
            message_id=_initial_skill_message_id(request.message_id, index),
            occurred_at=request.occurred_at,
            source=request.source,
        )
        decide(skill_activation, activation)
    for index, item in enumerate(request.additional_inputs):
        assignment = AssignConversationInput(
            context_id=request.invocation.context_id,
            run_id=request.invocation.run_id,
            origin=RunCommunicationOrigin(
                channel_id=item.channel_id,
                source_context_id=request.invocation.context_id,
                message_id=item.message_id,
            ),
            message_id=_initial_input_assignment_message_id(request.message_id, index),
            occurred_at=request.occurred_at,
            source=request.source,
        )
        decide(assign_input, assignment)
    admitted = require_closed_frozen_model_instance(
        current, model_type=ContextState, location="conversation.waiting_inputs"
    )
    for waiting in admitted.conversation_inputs:
        if waiting.channel_id is None or not waiting.unowned:
            continue
        candidates = conversation_candidate_runs(
            admitted, admitted.communication.posted_message(waiting.source_message_id)
        )
        if len(candidates) != 1 or (
            candidates[0].invocation.run_id != request.invocation.run_id
        ):
            continue
        decide(
            assign_input,
            AssignConversationInput(
                context_id=request.invocation.context_id,
                run_id=request.invocation.run_id,
                origin=RunCommunicationOrigin(
                    channel_id=waiting.channel_id,
                    source_context_id=waiting.source_context_id,
                    message_id=waiting.source_message_id,
                ),
                message_id=_waiting_input_assignment_message_id(
                    request.message_id, waiting.message_id
                ),
                occurred_at=request.occurred_at,
                source=request.source,
            ),
        )
    return tuple(messages)


def validate_context_post_source(
    command: PostCommunicationMessage, state: BaseModel
) -> None:
    current = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.communication.source"
    )
    if (
        current.record.lifecycle is not ContextLifecycle.OPEN
        or current.record.opened_message_id is None
    ):
        raise ContextCommandRefused("Context does not admit new communication")
    if command.receiving_run_id is not None:
        run_by_id(current, command.receiving_run_id)
    sender = current.communication.endpoint(
        command.sender_endpoint_id
    ).endpoint.descriptor
    origin = command.origin
    if origin is not None:
        if (
            not isinstance(sender, ContextEndpointDescriptor)
            or sender.context_id != origin.context_id
        ):
            raise ContextCommandRefused(
                "Communication provenance must match its actual registered sending Context"
            )
        if origin.context_id == current.record.context_id:
            if isinstance(origin, OperationCommunicationOrigin):
                permission_request = isinstance(
                    command.content, InteractionRequestContent
                ) and isinstance(command.content.request, ApprovalRequest)
                # A card that does not wait names a refusal for an operator
                # and needs no interactive origin; one that waits does.
                asks_for_a_decision = (
                    permission_request and command.content.request.waits_for_decision
                )
                validate_live_operation_permission_origin(
                    origin,
                    current,
                    require_interactive=not permission_request or asks_for_a_decision,
                )
                if not permission_request:
                    operation = current.operations.require(origin.operation_id)
                    if (
                        operation.phase is not OperationPhase.EXECUTING
                        or operation.authorization is None
                        or operation.authorization.state
                        is not OperationAuthorizationState.GRANTED
                        or operation.request.name
                        not in {
                            "communication.channel.send",
                            "email.send",
                            "email.reply",
                        }
                    ):
                        raise ContextCommandRefused(
                            "Communication requires its exact granted executing operation"
                        )
            else:
                run = run_by_id(current, origin.run_id)
                step = legacy_steps.step_by_id(current, origin.step_id)
                if (
                    (step.context_id, step.run_id) != (origin.context_id, origin.run_id)
                    or run.phase in SETTLED_RUN_PHASES
                    or step.terminal is not None
                ):
                    raise ContextCommandRefused(
                        "Communication requires its exact active originating Step"
                    )
        elif isinstance(origin, OperationCommunicationOrigin):
            raise ContextCommandRefused(
                "Operation permission requests belong to their actual Context"
            )
    if (
        isinstance(command.content, InteractionRequestContent)
        and command.content.subscription_id is not None
    ):
        # A subscription's refusal raises its card with no execution behind
        # it: the Context itself sends it, for a subscription still active.
        content = command.content
        subscription = current.events.get(command.content.subscription_id)
        if (
            origin is not None
            or content.context_id != current.record.context_id
            or not isinstance(sender, ContextEndpointDescriptor)
            or sender.context_id != current.record.context_id
            or subscription is None
            or subscription.cancelled
        ):
            raise ContextCommandRefused(
                "A subscription's approval requires its active subscription"
            )
        return
    if (
        isinstance(command.content, InteractionRequestContent)
        and command.content.run_id is None
    ):
        # A CodeRun's card belongs to its Context, which sends it itself.
        if (
            origin is not None
            or command.content.context_id != current.record.context_id
            or not isinstance(sender, ContextEndpointDescriptor)
            or sender.context_id != current.record.context_id
        ):
            raise ContextCommandRefused("A CodeRun's card is sent by its own Context")
        return
    if isinstance(command.content, InteractionRequestContent):
        content = command.content
        if (
            content.run_id is None
            or content.context_id != current.record.context_id
            or (
                not isinstance(origin, OperationCommunicationOrigin)
                and run_by_id(current, content.run_id).phase in SETTLED_RUN_PHASES
            )
        ):
            raise ContextCommandRefused(
                "Interaction request requires an available Run in its owning Context"
            )
        if origin is None or (origin.context_id, origin.run_id) != (
            content.context_id,
            content.run_id,
        ):
            raise ContextCommandRefused(
                "Interaction request must retain its exact authoring execution"
            )


def select_context_communication(state: BaseModel) -> CommunicationState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.communication.selector"
    ).communication


def select_context_resources(state: BaseModel, scope: ResourceScope) -> ResourceState:
    if scope is not ResourceScope.CONTEXT:
        raise ValueError("Context resource selector requires Context scope")
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.resources.selector"
    ).resources


def _authorize_conversation_assignment(data: BaseModel, state: BaseModel) -> bool:
    request = require_closed_frozen_model_instance(
        data,
        model_type=AssignConversationInput,
        location="conversation.assignment.input",
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="conversation.assignment.state"
    )
    return (
        request.context_id == context.record.context_id
        and context.record.lifecycle is ContextLifecycle.OPEN
    )


def _decide_conversation_assignment(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    del resolved
    request = require_closed_frozen_model_instance(
        data,
        model_type=AssignConversationInput,
        location="conversation.assignment.input",
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="conversation.assignment.state"
    )
    pending = next(
        (
            item
            for item in context.conversation_inputs
            if item.source_message_id == request.origin.message_id
            and item.source_context_id == request.origin.source_context_id
            and item.channel_id == request.origin.channel_id
        ),
        None,
    )
    if pending is None or not pending.unowned:
        raise ContextCommandRefused("Conversation input is absent or already assigned")
    posted = context.communication.posted_message(pending.source_message_id)
    candidates = conversation_candidate_runs(context, posted)
    if len(candidates) != 1 or candidates[0].invocation.run_id != request.run_id:
        raise ContextCommandRefused(
            "Conversation assignment requires its unique live candidate"
        )
    return (
        Message(
            meta=MessageMeta(
                id=request.message_id,
                name=CONVERSATION_INPUT_ASSIGNED,
                source=request.source,
                at=request.occurred_at,
            ),
            data=ConversationInputAssigned(
                context_id=request.context_id,
                run_id=request.run_id,
                origin=request.origin,
            ),
        ),
    )


def context_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        *received_message_definitions(),
        MessageDefinition(
            name=CONVERSATION_INPUT_ASSIGNED,
            scope=MessageScope.CONTEXT,
            payload=ConversationInputAssigned,
            schema_version=SchemaVersion(1),
            reducer=reduce_context_message,
        ),
        *resource_message_definitions(ResourceScope.CONTEXT, reduce_context_message),
        *settings_message_definitions(),
        *metadata_message_definitions(),
        *value_message_definitions(),
        *context_control_messages(),
        *context_creation_messages(),
        *run_naming_message_definitions(),
        *run_message_definitions(),
        *special_run_message_definitions(),
        *security_message_definitions(),
        *export_message_definitions(),
        *lifecycle_message_definitions(),
        *workspace_grant_message_definitions(),
        *interaction_message_definitions(),
        *delivery_message_definitions(reduce_context_delivery),
        observation_shown_message_definition(reduce_context_observation),
        *context_budget_unrelievable_message_definitions(),
        run_opening_brief_message_definition(reduce_context_observation),
        step_report_message_definition(reduce_context_observation),
        step_write_receipt_message_definition(reduce_context_observation),
        step_check_receipt_message_definition(reduce_context_observation),
        *syscall_message_definitions(reduce_context_operations),
        handle_ready_message_definition(reduce_context_observation),
        result_delivered_message_definition(),
        *work_message_definitions(reduce_context_work),
        *publication_message_definitions(),
        *event_message_definitions(reduce_context_event),
        *code_run_message_definitions(),
        inference_prompt_message_definition(),
        inference_admission_message_definition(),
        inference_termination_message_definition(),
        *context_editing_message_definitions(),
        carried_steps_message_definition(),
        workspace_handoff_message(),
        *delegation_message_definitions(),
        *routing_message_definitions(),
        maintained_history_message(),
        *schedule_message_definitions(reduce_context_schedule),
        context_changed_message_definition(reduce_context_observation),
        *plugin_message_definitions(),
        *skill_message_definitions(),
        *inference_skill_message_definitions(),
        *communication_message_definitions(
            reduce_context_communication, scope=MessageScope.CONTEXT
        ),
        MessageDefinition(
            name=CONTEXT_OPENED,
            scope=MessageScope.CONTEXT,
            payload=ContextOpened,
            schema_version=SchemaVersion(1),
            reducer=reduce_context_message,
        ),
        MessageDefinition(
            name=RUN_ADMITTED,
            scope=MessageScope.CONTEXT,
            payload=RunAdmitted,
            schema_version=context_message_version(RUN_ADMITTED),
            migration_chain=CONTEXT_MESSAGE_MIGRATIONS.get(RUN_ADMITTED),
            reducer=reduce_context_message,
        ),
    )


def context_command_definitions(
    execution_config: ExecutionConfig,
    *,
    message_definitions: EffectiveMessageDefinitionRegistry,
    skill_is_effective: SkillAvailability,
    delivery_policies: DeliveryPolicyResolver,
) -> tuple[CommandDefinition, ...]:
    skill_commands = skill_command_definitions(skill_is_effective=skill_is_effective)
    skill_activation = next(
        item for item in skill_commands if item.name == ACTIVATE_RUN_SKILL
    )
    communication_commands = communication_command_definitions(
        CommunicationDecisionDependencies(
            resource_validator=validate_registered_context_resources,
            delivery_planner=plan_provider_deliveries,
            state_selector=select_context_communication,
            resource_state_selector=select_context_resources,
            post_source_validator=validate_context_post_source,
        )
    )
    post_input = next(
        item for item in communication_commands if item.name == POST_MESSAGE
    )
    import_history = next(
        item for item in communication_commands if item.name == IMPORT_CHANNEL_HISTORY
    )
    assign_input = CommandDefinition(
        name=ASSIGN_CONVERSATION_INPUT,
        actor_scope=ActorScope.CONTEXT,
        input_model=AssignConversationInput,
        fingerprint_projector=default_fingerprint_projector(AssignConversationInput),
        authorizer=_authorize_conversation_assignment,
        decision=_decide_conversation_assignment,
        emitted_message_names=(CONVERSATION_INPUT_ASSIGNED,),
    )
    return (
        assign_input,
        *received_message_commands(),
        *settings_command_definitions(),
        *metadata_command_definitions(),
        *value_command_definitions(),
        *context_control_commands(),
        *context_creation_commands(),
        *special_run_command_definitions(),
        *security_command_definitions(),
        *export_command_definitions(),
        *lifecycle_command_definitions(),
        *workspace_grant_command_definitions(),
        *interaction_command_definitions(validate_context_post_source),
        *delivery_command_definitions(
            DeliveryCommandDependencies(
                state_selector=select_context_delivery,
                policy_resolver=delivery_policies,
            )
        ),
        *communication_commands,
        *file_shown_command_definitions(),
        *observation_shown_command_definitions(),
        *context_budget_unrelievable_command_definitions(),
        result_delivered_command_definition(),
        *run_command_definitions(
            execution_config, message_definitions=message_definitions
        ),
        *syscall_command_definitions(
            SyscallCommandDependencies(
                state_selector=select_context_operations,
                active_origin_validator=syscall_origin_is_active,
                visible_plugin_validator=plugin_is_visible,
                message_definitions=message_definitions,
            )
        ),
        *work_command_definitions(
            WorkCommandDependencies(state_selector=select_context_work)
        ),
        *schedule_command_definitions(select_context_schedules),
        *code_run_command_definitions(),
        inference_prompt_command_definition(),
        inference_termination_command_definition(),
        *delegation_command_definitions(),
        *routing_command_definitions(),
        *subscription_claim_command_definitions(),
        *context_editing_command_definitions(),
        carried_steps_command_definition(),
        *event_command_definitions(
            EventCommandDependencies(state_selector=select_context_events)
        ),
        *plugin_command_definitions(),
        *skill_commands,
        *inference_skill_command_definitions(skill_is_effective=skill_is_effective),
        CommandDefinition(
            name=OPEN_CONTEXT,
            actor_scope=ActorScope.CONTEXT,
            input_model=OpenContext,
            fingerprint_projector=default_fingerprint_projector(OpenContext),
            authorizer=_authorize_open,
            decision=_decide_open,
            emitted_message_names=(
                ENDPOINT_REGISTERED,
                CHANNEL_CREATED,
                MEMBER_ADDED,
                CONTEXT_OPENED,
            ),
        ),
        CommandDefinition(
            name=ADMIT_INFERENCE,
            actor_scope=ActorScope.CONTEXT,
            input_model=AdmitInference,
            fingerprint_projector=default_fingerprint_projector(AdmitInference),
            authorizer=_authorize_run,
            decision=partial(_decide_inference, skill_is_effective=skill_is_effective),
            emitted_message_names=(INFERENCE_ADMITTED,),
        ),
        CommandDefinition(
            name=ADMIT_CONVERSATION_INFERENCE,
            actor_scope=ActorScope.CONTEXT,
            input_model=AdmitConversationInference,
            fingerprint_projector=default_fingerprint_projector(
                AdmitConversationInference
            ),
            authorizer=_authorize_conversation,
            resolver=_resolve_conversation_message_ids,
            decision=partial(
                _decide_conversation,
                skill_activation=skill_activation,
                skill_is_effective=skill_is_effective,
                post_input=post_input,
                import_history=import_history,
                assign_input=assign_input,
                message_definitions=message_definitions,
            ),
            emitted_message_names=tuple(
                dict.fromkeys(
                    (
                        INFERENCE_ADMITTED,
                        *post_input.emitted_message_names,
                        *import_history.emitted_message_names,
                    )
                )
            ),
        ),
        CommandDefinition(
            name=ADMIT_CONVERSATION_RUN,
            actor_scope=ActorScope.CONTEXT,
            input_model=AdmitConversationRun,
            fingerprint_projector=default_fingerprint_projector(AdmitConversationRun),
            authorizer=_authorize_conversation,
            resolver=_resolve_conversation_message_ids,
            decision=partial(
                _decide_conversation,
                skill_activation=skill_activation,
                skill_is_effective=skill_is_effective,
                post_input=post_input,
                import_history=import_history,
                assign_input=assign_input,
                message_definitions=message_definitions,
            ),
            emitted_message_names=tuple(
                dict.fromkeys(
                    (
                        RUN_ADMITTED,
                        INFERENCE_ADMITTED,
                        RUN_SKILL_ACTIVATED,
                        CONVERSATION_INPUT_ASSIGNED,
                        *post_input.emitted_message_names,
                        *import_history.emitted_message_names,
                    )
                )
            ),
        ),
        CommandDefinition(
            name=ADMIT_RUN,
            actor_scope=ActorScope.CONTEXT,
            input_model=AdmitRun,
            fingerprint_projector=default_fingerprint_projector(AdmitRun),
            authorizer=_authorize_run,
            decision=partial(
                _decide_run,
                skill_activation=skill_activation,
                skill_is_effective=skill_is_effective,
                message_definitions=message_definitions,
            ),
            emitted_message_names=(
                RUN_ADMITTED,
                INFERENCE_ADMITTED,
                RUN_SKILL_ACTIVATED,
            ),
        ),
    )
