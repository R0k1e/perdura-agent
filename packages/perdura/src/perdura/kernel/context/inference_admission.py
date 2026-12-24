"""The native Inference request authority admitted with its input."""

from perdura.abi.context import ContextControlAction
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message, MessageMeta, MessageSource
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.code_run_definitions import (
    INFERENCE_REQUEST_RECORDED,
    continued_inference,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunSettlement,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.conversation import InferenceInvocation
from perdura.kernel.context.inference_reading import controlled_inference
from perdura.kernel.context.interrupted_request import (
    OpenRequestReader,
    interrupted_request,
    no_open_request,
    open_request_resolver,
)
from perdura.kernel.context.models import retain_definition_pins
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import (
    UnreadRunConfiguration,
    run_interaction_mode,
)
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.inbox.entries import inbox_entry, inbox_entry_named
from perdura.kernel.inbox.inputs import conversation_input, inbox_id, is_opening_input
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import original_invocation, run_by_id, run_position
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.definition_publication_names import INFERENCE_ADMITTED
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.maintenance_round import (
    idle_maintenance_inference_id,
    is_idle_maintenance,
)
from perdura.kernel.run.models import (
    CONTINUABLE_RUN_PHASES,
    RunFacts,
    RunInvocation,
    RunRecord,
)
from perdura.kernel.run.runtime_projection import explicit_run_security, run_flags
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict

INFERENCE_TERMINATED = parse_message_name("inference.terminated")
TERMINATE_INFERENCE = CommandName("inference.terminate")


class InferenceAdmitted(BaseModel):
    """Logical admission and its configuration body for the committing transaction.

    Only the admission is stored in the raw Message. The body goes into the
    existing content-addressed configuration records and is hydrated on replay.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    admission: InferenceAdmission
    configuration: ResolvedContext | None = None


def inputs_left_by_failed_inferences(
    state: ContextState, input_id: MessageId
) -> tuple[MessageId, ...]:
    """The inputs failed Inferences left that the next one, answering `input_id`, takes.

    An input is never lost: the next Inference takes every input an Inference
    that failed still holds, when it arrived before the input whose work the
    next one does. One that goes on with the work of an Inference that ran
    full began with that work's input. An Inference its owner asked to retry
    keeps its input for that retry.
    """

    continued = continued_inference(state, input_id)
    work = inbox_id(
        state, input_id if continued is None else continued.input_message_id
    )
    left: list[MessageId] = []
    # Inputs that ended stay in the order they arrived among the live ones.
    for entry in state.inbox.all_entries():
        if entry.message_id == work:
            return tuple(left)
        claim = entry.claimed_by
        if (
            _left_by_failed_inference(state, entry)
            and claim is not None
            and not (
                state.record.control_action is ContextControlAction.RETRY
                and state.record.control_inference_id == OperationId(claim.consumer_id)
            )
        ):
            left.append(entry.message_id)
    # A wake that is no conversation input came after every input held so far.
    return tuple(left)


def _held_by_continued_run(
    state: ContextState, entry: InboxEntry, admission: InferenceAdmission
) -> bool:
    """Whether a Run recorded before native execution held this input for it.

    That is the Run the Inference was recorded for, or one that failed or
    paused, which a recovery, a retry or a resume goes on with.
    """

    claim = entry.claimed_by
    if claim is None or claim.kind is not InputClaimKind.RUN:
        return False
    if admission.origin.run_id is not None and claim.consumer_id == str(
        admission.origin.run_id
    ):
        return True
    position = run_position(state, RunId(claim.consumer_id))
    return (
        position is not None
        and legacy_runs.run_at(state, position).phase in CONTINUABLE_RUN_PHASES
    )


def _left_by_failed_inference(state: ContextState, entry: InboxEntry) -> bool:
    """Whether an Inference that failed still holds this input.

    A failed Inference another one continued handed its input on already.
    """

    claim = entry.claimed_by
    if claim is None or claim.kind is not InputClaimKind.INFERENCE:
        return False
    code = state.code_runs
    holder = code.inference_admission(OperationId(claim.consumer_id))
    return (
        holder is not None
        and holder.lifecycle is not None
        and holder.lifecycle.phase is InferencePhase.FAILED
        and not code.is_continued(holder.origin.operation_id)
    )


def native_admission_fact(
    state: ContextState,
    *,
    invocation: InferenceInvocation,
    configuration: ResolvedContext,
    model_id: str | None,
    endpoint_id: EndpointId,
    skills: tuple[ExecutionSkillPin, ...],
    additional_input_ids: tuple[MessageId, ...] = (),
    message_id: MessageId,
    occurred_at: OccurredAt,
    source: MessageSource,
) -> Message:
    """Freeze a direct native request without creating a Run execution."""
    wake = invocation.wake_message_id
    maintenance = (
        wake is not None
        and invocation.communication_origin is None
        and invocation.operation_id
        == idle_maintenance_inference_id(state.record.context_id, wake)
    )
    if invocation.maintenance != maintenance:
        raise ContextCommandRefused(
            "Maintenance requires its exact committed wake identity"
        )
    original: InferenceInvocation | RunInvocation = invocation
    if invocation.recovery_of is not None:
        original = original_invocation(state, run_by_id(state, invocation.recovery_of))
    previous = None
    if (
        invocation.communication_origin is None
        and invocation.input_message_id == state.record.control_message_id
        and state.record.control_action
        in {ContextControlAction.RESUME, ContextControlAction.RETRY}
        and (
            state.record.control_execution_id is not None
            or state.record.control_inference_id is not None
        )
    ):
        previous = controlled_inference(state)
        expected = (
            InferencePhase.PAUSED
            if state.record.control_action is ContextControlAction.RESUME
            else InferencePhase.FAILED
        )
        if previous is not None:
            if previous.lifecycle is None or previous.lifecycle.phase is not expected:
                raise ContextCommandRefused(
                    "Inference continuation requires its exact terminal predecessor"
                )
        else:
            retained_id = state.record.control_execution_id
            if retained_id is None:
                raise ContextCommandRefused(
                    "Inference continuation requires its retained predecessor"
                )
            retained = run_by_id(state, retained_id)
            if retained.phase.value != expected.value:
                raise ContextCommandRefused(
                    "Retained execution continuation requires its exact terminal predecessor"
                )
            original = original_invocation(state, retained)
    input_id = (
        original.input_message_id
        if previous is None
        else previous.origin.input_message_id
    )
    communication = (
        original.communication_origin
        if previous is None
        else previous.communication_origin
    )
    if input_id is None or invocation.input_message_id is None:
        raise ContextCommandRefused("Inference admission requires its actual input")
    settled = inbox_entry_named(state, input_id, CODE_RUN_SETTLED)
    answers = (
        ()
        if settled is None
        else CodeRunSettlement.model_validate(settled.body).unread_answers
    )

    additional_input_ids = tuple(
        dict.fromkeys(
            (
                *additional_input_ids,
                *(
                    answer
                    for answer in answers
                    if (entry := conversation_input(state, answer)) is not None
                    and entry.unowned
                ),
                *(
                    ()
                    if invocation.maintenance
                    else inputs_left_by_failed_inferences(state, input_id)
                ),
            )
        )
    )
    return Message(
        meta=MessageMeta(
            id=message_id, name=INFERENCE_ADMITTED, at=occurred_at, source=source
        ),
        data=InferenceAdmitted(
            admission=InferenceAdmission(
                context_id=state.record.context_id,
                origin=ContextInferenceOrigin(
                    operation_id=invocation.operation_id,
                    input_message_id=input_id,
                ),
                admission_message_id=message_id,
                admitted_at=occurred_at,
                request_message_id=invocation.wake_message_id
                or invocation.input_message_id,
                continued_from=None
                if previous is None
                else previous.origin.operation_id,
                additional_input_ids=additional_input_ids,
                communication_origin=communication,
                model_id=model_id,
                configuration_ref=configuration_ref(configuration),
                request_flags=explicit_run_security(configuration),
                interaction_mode=configuration.settings.interaction_mode
                or RunInteractionMode.INTERACTIVE,
                permission_goal_epoch=state.record.permission_goal_epoch,
                goal_revision=state.code_runs.goal_revision.value,
                responsible_endpoint_id=endpoint_id,
                maintenance=invocation.maintenance,
                execution_skills=skills,
            ),
            configuration=configuration,
        ),
    )


class InferenceTerminated(BaseModel):
    """A native inference whose operator or failed dispatch ended its input."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    inference_id: OperationId
    phase: InferencePhase
    failure: RunFailure | None = None


class TerminateInference(InferenceTerminated):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def _termination(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    if not isinstance(data, TerminateInference) or not isinstance(state, ContextState):
        raise ValueError("Inference termination requires its typed Context")
    if data.phase not in {
        InferencePhase.FAILED,
        InferencePhase.CANCELLED,
        InferencePhase.PAUSED,
    }:
        raise ContextCommandRefused(
            "Only cancellation, pause and failure use explicit Inference termination"
        )
    active = state.code_runs.active_inference()
    if (
        data.context_id != state.record.context_id
        or active is None
        or active.origin.operation_id != data.inference_id
    ):
        raise ContextCommandRefused(
            "Inference termination must name the active admission"
        )
    if (data.phase is InferencePhase.FAILED) != (data.failure is not None):
        raise ContextCommandRefused("Only a failed Inference carries a failure")
    return (
        *interrupted_request(
            state, data.inference_id, resolved, at=data.occurred_at, source=data.source
        ),
        Message(
            meta=MessageMeta(
                id=data.message_id,
                name=INFERENCE_TERMINATED,
                at=data.occurred_at,
                source=data.source,
            ),
            data=InferenceTerminated(
                context_id=data.context_id,
                inference_id=data.inference_id,
                phase=data.phase,
                failure=data.failure,
            ),
        ),
    )


def _reduce_termination(state: BaseModel, message: Message) -> ContextState:
    data = message.data
    if (
        not isinstance(state, ContextState)
        or not isinstance(data, InferenceTerminated)
        or data.context_id != state.record.context_id
    ):
        raise ValueError("Inference termination belongs to its owning Context")
    return state.model_copy(
        update={
            "code_runs": state.code_runs.with_inference_lifecycle(
                data.inference_id,
                InferenceLifecycle(
                    phase=data.phase,
                    terminal_message_id=message.meta.id,
                    settled_at=message.meta.at,
                    failure=data.failure,
                ),
            )
        }
    )


def inference_termination_message_definition() -> MessageDefinition:
    return MessageDefinition(
        name=INFERENCE_TERMINATED,
        scope=MessageScope.CONTEXT,
        payload=InferenceTerminated,
        schema_version=SchemaVersion(1),
        reducer=_reduce_termination,
    )


def inference_termination_command_definition(
    open_request: OpenRequestReader = no_open_request,
) -> CommandDefinition:
    return CommandDefinition(
        name=TERMINATE_INFERENCE,
        actor_scope=ActorScope.CONTEXT,
        input_model=TerminateInference,
        fingerprint_projector=default_fingerprint_projector(TerminateInference),
        authorizer=lambda request, state: isinstance(request, TerminateInference)
        and isinstance(state, ContextState)
        and request.context_id == state.record.context_id,
        decision=_termination,
        resolver=open_request_resolver(
            TerminateInference, lambda data: data.context_id, open_request
        ),
        emitted_message_names=(INFERENCE_REQUEST_RECORDED, INFERENCE_TERMINATED),
    )


def inference_admission_message_id(run_admission_id: MessageId) -> MessageId:
    return MessageId(derive_intent_digest("inference.admitted", str(run_admission_id)))


def admitted_inference_fact(
    state: ContextState,
    run: RunRecord,
    *,
    run_admission_id: MessageId,
    occurred_at: OccurredAt,
    source: MessageSource,
) -> tuple[Message, ...]:
    """Freeze the authority of the actual input as part of its admission."""

    invocation = run.invocation
    original = original_invocation(state, run)
    if original.input_message_id is None or invocation.input_message_id is None:
        # Old fixture admissions can describe a Run without an Inference input.
        # The native dispatcher never starts one as a model request.
        return ()
    message_id = inference_admission_message_id(run_admission_id)
    return (
        Message(
            meta=MessageMeta(
                id=message_id,
                name=INFERENCE_ADMITTED,
                at=occurred_at,
                source=source,
            ),
            data=InferenceAdmitted(
                admission=InferenceAdmission(
                    context_id=state.record.context_id,
                    origin=ContextInferenceOrigin(
                        run_id=invocation.run_id,
                        operation_id=invocation.operation_id,
                        input_message_id=original.input_message_id,
                    ),
                    admission_message_id=message_id,
                    admitted_at=occurred_at,
                    request_message_id=invocation.input_message_id,
                    communication_origin=original.communication_origin,
                    model_id=run.effective_model_id,
                    configuration_ref=configuration_ref(run.configuration),
                    request_flags=run_flags(run),
                    interaction_mode=run_interaction_mode(run)
                    or RunInteractionMode.INTERACTIVE,
                    permission_goal_epoch=run.permission_goal_epoch,
                    goal_revision=state.code_runs.goal_revision.value,
                    responsible_endpoint_id=run.responsible_endpoint_id,
                    maintenance=is_idle_maintenance(invocation),
                    execution_skills=run.execution_skills,
                ),
                configuration=run.configuration,
            ),
        ),
    )


def _reduce(state: ContextState, message: Message) -> ContextState:
    data = message.data
    if not isinstance(data, InferenceAdmitted):
        raise ValueError("Inference admission must have its typed logical fact")
    admission = data.admission
    if (
        admission.context_id != state.record.context_id
        or admission.admission_message_id != message.meta.id
        or admission.admitted_at != message.meta.at
        or admission.lifecycle is not None
        or admission.current_execution_skills is not None
    ):
        raise ValueError("Inference admission belongs to its exact Context and Message")
    return project_inference_admission(
        state, admission, configuration=data.configuration
    )


def project_inference_admission(
    state: ContextState,
    admission: InferenceAdmission,
    *,
    configuration: ResolvedContext | None = None,
) -> ContextState:
    code = state.code_runs
    if code.inference_admission(admission.origin.operation_id) is not None or (
        admission.origin.run_id is not None
        and code.admission_for_legacy_run(admission.origin.run_id) is not None
    ):
        raise ValueError("Inference admission identity is already committed")
    if configuration is not None and not isinstance(
        configuration, UnreadRunConfiguration
    ):
        if configuration_ref(configuration) != admission.configuration_ref:
            raise ValueError(
                "Inference configuration content differs from its admission"
            )
        state = state.with_inference_configuration(configuration)
    position = (
        None
        if admission.origin.run_id is None
        else run_position(state, admission.origin.run_id)
    )
    if position is None and admission.legacy_proof_message_id is None:
        if configuration is None or isinstance(configuration, UnreadRunConfiguration):
            raise ValueError(
                "A native Inference requires its admitted configuration body"
            )
        input_id = inbox_id(state, admission.origin.input_message_id)
        primary = conversation_input(state, input_id)
        if primary is None and not (
            admission.maintenance
            or is_opening_input(state, input_id)
            or inbox_entry(state, input_id) is not None
            or admission.request_message_id == state.record.control_message_id
        ):
            raise ContextCommandRefused(
                "Inference admission requires the actual Context input"
            )
        input_ids = frozenset((input_id, *admission.additional_input_ids))
        selected = tuple(
            entry
            for entry in state.inbox.all_entries()
            if entry.message_id in input_ids
        )
        predecessors: set[str] = set()
        continued_from = admission.continued_from
        while continued_from is not None:
            prior = code.inference_admission(continued_from)
            if (
                prior is None
                or prior.lifecycle is None
                or prior.lifecycle.phase
                not in {InferencePhase.PAUSED, InferencePhase.FAILED}
                or prior.origin.input_message_id != admission.origin.input_message_id
                or str(continued_from) in predecessors
            ):
                raise ContextCommandRefused(
                    "Inference continuation must preserve its terminal input"
                )
            predecessors.add(str(continued_from))
            continued_from = prior.continued_from
        # Inputs an Inference that failed left pass to this one, and so does
        # the input of a Run recorded before native execution it goes on with.
        handed_on = frozenset(
            entry.message_id
            for entry in selected
            if (
                entry.message_id in admission.additional_input_ids
                and _left_by_failed_inference(state, entry)
            )
            or (
                entry.message_id == input_id
                and _held_by_continued_run(state, entry, admission)
            )
        )
        if any(
            entry.claimed
            and entry.message_id not in handed_on
            and not (
                entry.message_id == input_id
                and entry.claimed_by is not None
                and entry.claimed_by.kind is InputClaimKind.INFERENCE
                and entry.claimed_by.consumer_id in predecessors
            )
            for entry in selected
        ) or any(
            conversation_input(state, extra) is None
            for extra in admission.additional_input_ids
        ):
            raise ContextCommandRefused(
                "The Inference input already has a consumer or is absent"
            )
        if selected:
            claim = InputClaim(
                kind=InputClaimKind.INFERENCE,
                consumer_id=str(admission.origin.operation_id),
            )
            # Each input it takes is unclaimed or held by an Inference that
            # failed, and so live.
            state = state.model_copy(
                update={
                    "inbox": state.inbox.replaced(
                        {
                            entry.message_id: entry.model_copy(
                                update={"claimed_by": claim}
                            )
                            for entry in state.inbox.entries
                            if entry.message_id in input_ids
                            and (not entry.claimed or entry.message_id in handed_on)
                        }
                    )
                }
            )
        state = state.model_copy(
            update={
                "definition_pins": retain_definition_pins(
                    state.definition_pins,
                    (
                        item.binding
                        for item in configuration.plugins
                        if item.binding is not None
                    ),
                )
            }
        )
    lifecycle = admission.lifecycle
    if lifecycle is None:
        lifecycle = (
            InferenceLifecycle()
            if position is None
            else retained_lifecycle(legacy_runs.run_at(state, position))
        )
    projected = admission.model_copy(update={"lifecycle": lifecycle})
    return state.model_copy(
        update={"code_runs": code.with_inference_admission(projected)}
    )


def retained_lifecycle(run: RunFacts) -> InferenceLifecycle | None:
    """Translate only exact lifecycle evidence on a historical native Run."""
    if run.phase is RunPhase.QUEUED:
        return InferenceLifecycle()
    phases = {
        RunPhase.SUCCEEDED: InferencePhase.SUCCEEDED,
        RunPhase.FAILED: InferencePhase.FAILED,
        RunPhase.CANCELLED: InferencePhase.CANCELLED,
        RunPhase.PAUSED: InferencePhase.PAUSED,
    }
    phase = phases.get(run.phase)
    if phase is None or run.transition_message_id is None or run.settled_at is None:
        return None
    if phase is InferencePhase.FAILED and run.error is None:
        return None
    return InferenceLifecycle(
        phase=phase,
        terminal_message_id=run.transition_message_id,
        settled_at=run.settled_at,
        failure=run.error if phase is InferencePhase.FAILED else None,
    )


def retained_inference_admission(
    state: ContextState,
    *,
    run_id: RunId,
    inference_id: OperationId,
    model_id: str,
    evidence_message_id: MessageId,
) -> ContextState:
    """Derive authority only from an old Run and its actual native request."""

    if state.code_runs.inference_admission(inference_id) is not None:
        return state
    position = run_position(state, run_id)
    if position is None:
        return state
    run = legacy_runs.run_at(state, position)
    if run.invocation.operation_id != inference_id or run.request_flags is None:
        return state
    try:
        reference = configuration_ref(run.configuration)
    except ValueError:
        return state
    admission = historical_admission_record(
        run,
        original=original_invocation(state, run),
        configuration=reference,
        inference_id=inference_id,
        model_id=model_id,
        evidence_message_id=evidence_message_id,
        goal_revision=state.code_runs.goal_revision.value,
        interaction_mode=run_interaction_mode(run),
    )
    return state if admission is None else project_inference_admission(state, admission)


def historical_admission_record(
    run: RunFacts,
    *,
    original: RunInvocation,
    configuration: RunConfigurationRef,
    inference_id: OperationId,
    model_id: str,
    evidence_message_id: MessageId,
    goal_revision: int,
    interaction_mode: RunInteractionMode | None = None,
) -> InferenceAdmission | None:
    """Materialize only authority identified by actual retained native evidence."""

    invocation = run.invocation
    if (
        invocation.operation_id != inference_id
        or run.admitted_message_id is None
        or run.admitted_at is None
        or original.input_message_id is None
        or invocation.input_message_id is None
        or run.request_flags is None
    ):
        return None
    return InferenceAdmission(
        context_id=invocation.context_id,
        origin=ContextInferenceOrigin(
            run_id=invocation.run_id,
            operation_id=inference_id,
            input_message_id=original.input_message_id,
        ),
        admission_message_id=run.admitted_message_id,
        admitted_at=run.admitted_at,
        legacy_proof_message_id=evidence_message_id,
        request_message_id=invocation.input_message_id,
        communication_origin=original.communication_origin,
        model_id=model_id,
        configuration_ref=configuration,
        request_flags=run.request_flags,
        interaction_mode=interaction_mode,
        permission_goal_epoch=run.permission_goal_epoch,
        goal_revision=goal_revision,
        responsible_endpoint_id=run.responsible_endpoint_id,
        maintenance=is_idle_maintenance(invocation),
        execution_skills=run.execution_skills,
        lifecycle=retained_lifecycle(run),
    )


def inference_admission_message_definition() -> MessageDefinition:
    return MessageDefinition(
        name=INFERENCE_ADMITTED,
        scope=MessageScope.CONTEXT,
        payload=InferenceAdmitted,
        schema_version=SchemaVersion(1),
        reducer=_reduce,
    )
