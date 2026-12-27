"""Admit an Inference: freeze its authority and give it its inputs.

An Inference answers one input and may take others that wait beside it. Its
row, its configuration and its claims are written in one transaction, so an
input has either no Inference or exactly one that will end.
"""

from __future__ import annotations

from collections.abc import Iterator

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.commands import (
    ADMIT_CONVERSATION_INFERENCE,
    ADMIT_INFERENCE,
    AdmitConversationInference,
    AdmitInference,
    ContextCommandRefused,
)
from perdura.kernel.context.configuration_rows import keep_configuration
from perdura.kernel.context.flag_rows import carried_flags
from perdura.kernel.context.inference_admission import InferenceAdmitted
from perdura.kernel.context.inference_commands import active_inference, work_input
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.context.lost_inferences import (
    has_answered,
    has_begun,
    held_inputs,
    inference_phase,
    newest_inference,
)
from perdura.kernel.context.open_lineage import require_open_lineage
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import (
    ENDPOINT,
    INFERENCE,
    INPUT,
    ContextTransaction,
    context_record,
)
from perdura.kernel.context.section_rows import open_maintenance
from perdura.kernel.context.settled_code import settlement_of
from perdura.kernel.context.skill.commands import SkillAvailability
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.inbox.claims import (
    end_inputs,
    find_input,
    goal_revision,
    is_opening_input,
    sound_input,
)
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.kernel.messaging.definition_publication_names import INFERENCE_ADMITTED
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.kernel.run.maintenance_round import idle_maintenance_inference_id
from perdura.kernel.run.runtime_projection import explicit_run_security
from perdura.primitive.identities import (
    CommandName,
    EndpointId,
    MessageId,
    OperationId,
)

# What a control of the Context goes on with.
_CONTINUES = {
    ContextControlAction.RESUME: InferencePhase.PAUSED,
    ContextControlAction.RETRY: InferencePhase.FAILED,
}


def admission_commands(
    skill_is_effective: SkillAvailability,
) -> dict[CommandName, RowCommand[ContextTransaction]]:
    """The two admissions, given how a configuration offers its Skills."""

    def admit_inference(tx: ContextTransaction, data: AdmitInference) -> None:
        context = tx.context
        if (
            data.invocation.context_id != context.context_id
            or context.opened_message_id is None
        ):
            raise ContextCommandRefused("An Inference requires its opened Context")
        if data.invocation.communication_origin is not None:
            raise ContextCommandRefused(
                "Conversation input requires atomic conversation admission"
            )
        _make_way(tx, data.invocation.operation_id)
        try:
            endpoint_id = _resolved_responsible(tx, data)
        except ValueError as error:
            raise ContextCommandRefused(str(error)) from error
        _require_distinct_inputs(
            tx, data.additional_input_ids, data.invocation.wake_message_id
        )
        _admit(
            tx,
            data,
            endpoint_id=endpoint_id,
            skills=_skills(tx, data, skill_is_effective),
            taken=data.additional_input_ids,
        )

    def admit_conversation(
        tx: ContextTransaction, data: AdmitConversationInference
    ) -> None:
        context, origin = tx.context, data.invocation.communication_origin
        if (
            data.invocation.context_id != context.context_id
            or context.lifecycle is not ContextLifecycle.OPEN
        ):
            raise ContextCommandRefused("An Inference requires its open Context")
        _make_way(tx, data.invocation.operation_id)
        pending = (
            None
            if origin is None
            else next(
                (
                    entry
                    for entry in tx.where(INPUT, "source", str(origin.message_id))
                    if entry.source_context_id == origin.source_context_id
                    and entry.channel_id == origin.channel_id
                ),
                None,
            )
        )
        if pending is None or pending.claimed:
            raise ContextCommandRefused(
                "Conversation input is absent or already assigned"
            )
        endpoint_id = context.responsible_endpoint_id
        if endpoint_id is None or _descriptor(tx, endpoint_id) != data.responsible:
            raise ContextCommandRefused(
                "Conversation admission requires the actual responsible endpoint"
            )
        leaf = data.configuration.lineage[-1]
        if (leaf.context_id, leaf.revision) != (context.context_id, context.revision):
            raise ContextCommandRefused("Conversation configuration is stale")
        _require_distinct_inputs(tx, data.claimed_input_ids, pending.message_id)
        if any(
            (entry := tx.get(INPUT, str(input_id))) is None or entry.claimed
            for input_id in data.claimed_input_ids
        ):
            raise ContextCommandRefused(
                "An inference claims only distinct pending inputs beside its wake"
            )
        _admit(
            tx,
            data,
            endpoint_id=endpoint_id,
            skills=_skills(tx, data, skill_is_effective),
            taken=data.claimed_input_ids,
        )

    return {
        ADMIT_INFERENCE: row_command(AdmitInference, admit_inference),
        ADMIT_CONVERSATION_INFERENCE: row_command(
            AdmitConversationInference, admit_conversation
        ),
    }


def resolve_inference_configuration(
    rows: RowReader,
    lineage: ContextLineage,
    *,
    defaults: ExecutionSettings | ResolvedSettings,
    input_message_id: MessageId | None,
) -> ResolvedContext:
    """Resolve one Inference's configuration under the flags of its request.

    The flags are the request's own, never Workspace settings.
    """

    flags = carried_flags(
        rows,
        input_message_id,
        instance=RequestFlags(sandbox=lineage.sandbox, approval=lineage.approval),
    )
    return resolve_context(
        lineage,
        defaults=defaults,
        run_sandbox=flags.sandbox,
        run_approval=flags.approval,
    )


def _admit(
    tx: ContextTransaction,
    data: AdmitInference | AdmitConversationInference,
    *,
    endpoint_id: EndpointId,
    skills: tuple[ExecutionSkillPin, ...],
    taken: tuple[MessageId, ...],
) -> None:
    context, invocation = tx.context, data.invocation
    wake, answered = invocation.wake_message_id, invocation.input_message_id
    idle_maintenance = (
        wake is not None
        and invocation.communication_origin is None
        and invocation.operation_id
        == idle_maintenance_inference_id(context.context_id, wake)
    )
    if invocation.maintenance != idle_maintenance:
        raise ContextCommandRefused(
            "Maintenance requires its exact committed wake identity"
        )
    again = active_inference(tx)
    if again is None and (
        tx.number(INFERENCE, str(invocation.operation_id)) is not None
    ):
        raise ContextCommandRefused("Inference admission identity is already committed")
    if answered is None:
        raise ContextCommandRefused("Inference admission requires its actual input")
    keeps_lead = again is not None and invocation.communication_origin in (
        None,
        again.communication_origin,
    )
    previous = (
        _controlled_predecessor(tx, answered)
        if invocation.communication_origin is None and not keeps_lead
        else None
    )
    maintenance = idle_maintenance or (previous is not None and previous.maintenance)
    led_by = again if again is not None and keeps_lead else previous
    input_id = answered if led_by is None else led_by.origin.input_message_id
    entry = find_input(tx, input_id)
    if entry is None and not (
        maintenance
        or is_opening_input(tx, input_id)
        or (wake or answered) == context.control_message_id
    ):
        raise ContextCommandRefused(
            "Inference admission requires the actual Context input"
        )
    left = () if maintenance else _left_by_failed_inferences(tx, input_id)
    extra = tuple(
        dict.fromkeys((*taken, *_answers_code_left(tx, entry, input_id), *left))
    )
    admission = asked = InferenceAdmission(
        context_id=context.context_id,
        origin=ContextInferenceOrigin(
            operation_id=invocation.operation_id, input_message_id=input_id
        ),
        admission_message_id=data.message_id,
        admitted_at=data.occurred_at,
        request_message_id=wake or answered,
        continued_from=None if previous is None else previous.origin.operation_id,
        additional_input_ids=extra,
        communication_origin=invocation.communication_origin
        if previous is None
        else previous.communication_origin,
        model_id=data.responsible.driver.model_id
        or data.configuration.settings.default_model_id,
        configuration_ref=configuration_ref(data.configuration),
        request_flags=explicit_run_security(data.configuration),
        interaction_mode=data.configuration.settings.interaction_mode
        or RunInteractionMode.INTERACTIVE,
        permission_goal_epoch=context.permission_goal_epoch,
        goal_revision=goal_revision(tx),
        responsible_endpoint_id=endpoint_id,
        maintenance=maintenance,
        execution_skills=skills,
        lifecycle=InferenceLifecycle(),
    )
    if again is not None:
        admission = again.model_copy(update={"additional_input_ids": extra})
        if not keeps_lead:
            admission = _led_by_message(admission, asked)
    _claim(tx, admission, entry, extra, handed_on=frozenset(left))
    configuration = None if keeps_lead else data.configuration
    if configuration is not None:
        keep_configuration(tx, configuration)
    tx.put(admission)
    fact = admission.model_copy(
        update={"lifecycle": None, "current_execution_skills": None}
    )
    tx.fact(
        data.message_id,
        INFERENCE_ADMITTED,
        InferenceAdmitted(admission=fact, configuration=configuration),
        at=data.occurred_at,
        source=data.source,
    )
    if maintenance:
        open_maintenance(tx, invocation.operation_id)
    end_inputs(tx)


def _led_by_message(
    admission: InferenceAdmission, asked: InferenceAdmission
) -> InferenceAdmission:
    """The Inference once a message leads it: what it answers, when and how.

    The message brings its own request flags, and with them a configuration.
    """

    return admission.model_copy(
        update={
            "origin": admission.origin.model_copy(
                update={"input_message_id": asked.origin.input_message_id}
            ),
            "request_message_id": asked.request_message_id,
            "communication_origin": asked.communication_origin,
            "admitted_at": asked.admitted_at,
            "configuration_ref": asked.configuration_ref,
            "request_flags": asked.request_flags,
            "model_id": asked.model_id,
            "interaction_mode": asked.interaction_mode,
        }
    )


def _claim(
    tx: ContextTransaction,
    admission: InferenceAdmission,
    entry: InboxEntry | None,
    extra: tuple[MessageId, ...],
    *,
    handed_on: frozenset[MessageId],
) -> None:
    """Make the Inference the consumer of its input and of the ones beside it.

    It takes what nobody claimed, what an Inference that failed left, and the
    input of the Inferences it continues.
    """

    continued = {
        str(prior.origin.operation_id) for prior in _continued_chain(tx, admission)
    }
    claim = InputClaim(
        kind=InputClaimKind.INFERENCE,
        consumer_id=str(admission.origin.operation_id),
    )
    for input_id in dict.fromkeys(
        (*(() if entry is None else (entry.message_id,)), *extra)
    ):
        held = tx.get(INPUT, str(input_id))
        if held is None or not (
            held.claimed_by is None
            or input_id in handed_on
            or (
                entry is not None
                and input_id == entry.message_id
                and held.claimed_by.kind is InputClaimKind.INFERENCE
                and held.claimed_by.consumer_id in continued
            )
        ):
            raise ContextCommandRefused(
                "The Inference input already has a consumer or is absent"
            )
        tx.put(held.model_copy(update={"claimed_by": claim}))


def _continued_chain(
    tx: ContextTransaction, admission: InferenceAdmission
) -> Iterator[InferenceAdmission]:
    """The Inferences this one goes on with, back to the first."""

    seen: set[str] = set()
    prior_id = admission.continued_from
    while prior_id is not None:
        prior = tx.sound_row(INFERENCE, str(prior_id))
        if (
            prior is None
            or prior.lifecycle is None
            or not prior.lifecycle.phase.unanswered
            or prior.origin.input_message_id != admission.origin.input_message_id
            or str(prior_id) in seen
        ):
            raise ContextCommandRefused(
                "Inference continuation must preserve its terminal input"
            )
        seen.add(str(prior_id))
        yield prior
        prior_id = prior.continued_from


def _controlled(tx: ContextTransaction) -> InferenceAdmission | None:
    """The Inference the last control of the Context named."""

    context = tx.context
    if context.control_inference_id is not None:
        return tx.sound_row(INFERENCE, str(context.control_inference_id))
    if context.control_execution_id is None:
        return None
    named = tx.sound_where(INFERENCE, "legacy_run", str(context.control_execution_id))
    return named[0] if named else None


def _controlled_predecessor(
    tx: ContextTransaction, answered: MessageId
) -> InferenceAdmission | None:
    """The Inference a person asked to resume or retry, when this answers that."""

    context = tx.context
    action = context.control_action
    if answered != context.control_message_id or action not in _CONTINUES:
        return None
    if context.control_inference_id is None and context.control_execution_id is None:
        return None
    previous = _controlled(tx)
    if (
        previous is None
        or previous.lifecycle is None
        or previous.lifecycle.phase is not _CONTINUES[action]
    ):
        raise ContextCommandRefused(
            "Inference continuation requires its exact terminal predecessor"
        )
    return previous


def _answers_code_left(
    tx: ContextTransaction, entry: InboxEntry | None, input_id: MessageId
) -> tuple[MessageId, ...]:
    """The answers the settled code this Inference is told of never read."""

    if entry is None or entry.message_id != input_id or entry.name != CODE_RUN_SETTLED:
        return ()
    return tuple(
        answer
        for answer in settlement_of(tx, entry.body).unread_answers
        if (held := sound_input(tx, answer)) is not None and held.claimed_by is None
    )


def _left_by_failed_inferences(
    tx: ContextTransaction, input_id: MessageId
) -> tuple[MessageId, ...]:
    """The inputs failed Inferences left that the one answering `input_id` takes.

    An input is never lost: the next Inference takes every input an Inference
    that failed still holds, when it arrived before the input whose work the
    next one does. One that goes on with the work of an Inference that ran
    full began with that work's input. An Inference its owner asked to retry
    keeps its input for that retry.
    """

    context = tx.context
    work = find_input(tx, work_input(tx, input_id))
    retried = (
        _controlled(tx)
        if context.control_action is ContextControlAction.RETRY
        else None
    )
    kept_for_retry = None if retried is None else str(retried.origin.operation_id)
    left: list[MessageId] = []
    for entry in sound_inputs(tx, "live"):
        claim = entry.claimed_by
        if work is not None and entry.position >= work.position:
            # A wake that is no input came after every input held so far.
            continue
        if (
            claim is None
            or claim.kind is not InputClaimKind.INFERENCE
            or claim.consumer_id == kept_for_retry
        ):
            continue
        if (
            inference_phase(tx, claim.consumer_id) is InferencePhase.FAILED
            # One that another continued handed its input on already.
            and not tx.keys(INFERENCE, "continues", claim.consumer_id)
        ):
            left.append(entry.message_id)
    return tuple(left)


def _skills(
    tx: ContextTransaction,
    data: AdmitInference | AdmitConversationInference,
    skill_is_effective: SkillAvailability,
) -> tuple[ExecutionSkillPin, ...]:
    """The Skills the last Inference ended with, as far as they still apply."""

    last = newest_inference(tx)
    selected: tuple[InitialRunSkill | ExecutionSkillPin, ...]
    if not has_begun(tx):
        selected = tx.context.creation_skills
    else:
        # What a damaged row held is unknown: the Agent loads what it needs again.
        selected = last.effective_skills if isinstance(last, InferenceAdmission) else ()
    # A creation that perdura-agent 0.1.4 or older accepted may name one twice.
    once = {item.name: item for item in selected}
    return tuple(
        ExecutionSkillPin(
            plugin_name=item.plugin_name,
            name=item.name,
            activation_message_id=data.message_id,
        )
        for item in sorted(once.values(), key=lambda skill: skill.name)
        if skill_is_effective(data.configuration, item.plugin_name, item.name)
    )


def _make_way(tx: ContextTransaction, operation_id: OperationId) -> None:
    """Refuse a second Inference; one no model answered may be admitted again.

    It gives back what it took, and takes that again with the rest. Its record
    stays the one of its first admission, with these inputs.
    """

    active = active_inference(tx)
    if active is None:
        return
    if active.origin.operation_id != operation_id or has_answered(tx, operation_id):
        raise ContextCommandRefused("A Context already owns an active Inference")
    for entry in held_inputs(tx, str(operation_id)):
        tx.put(entry.model_copy(update={"claimed_by": None}))


def _require_distinct_inputs(
    tx: ContextTransaction,
    input_ids: tuple[MessageId, ...],
    wake: MessageId | None,
) -> None:
    if len(set(input_ids)) != len(input_ids) or any(
        input_id == wake or tx.number(INPUT, str(input_id)) is None
        for input_id in input_ids
    ):
        raise ContextCommandRefused(
            "An inference claims only distinct pending inputs beside its wake"
        )


def _descriptor(
    tx: ContextTransaction, endpoint_id: EndpointId
) -> ContextEndpointDescriptor | None:
    row = tx.get(ENDPOINT, str(endpoint_id))
    descriptor = None if row is None else row.endpoint.descriptor
    return descriptor if isinstance(descriptor, ContextEndpointDescriptor) else None


def _resolved_responsible(tx: ContextTransaction, data: AdmitInference) -> EndpointId:
    """Check the actual Context lineage and immutable request authority."""

    context, lineage, configuration = tx.context, data.lineage, data.configuration
    if context.paused:
        raise ValueError("A paused Context queues input until resume")
    if lineage.nodes[-1] != context_record(tx):
        raise ValueError("Inference lineage is stale for its owning Context")
    require_open_lineage(lineage.nodes)
    endpoint_id = context.responsible_endpoint_id
    if endpoint_id is None:
        raise ValueError("An Inference requires an actual responsible endpoint")
    descriptor = _descriptor(tx, endpoint_id)
    if descriptor is None or descriptor.context_id != context.context_id:
        raise ValueError("The responsible endpoint belongs to another Context")
    if descriptor != data.responsible:
        raise ValueError("The responsible endpoint changed")
    defaults = ResolvedSettings(
        values=configuration.settings,
        origin={item.name: item.scope for item in configuration.setting_origins},
        plugin_configurations=configuration.instance_configurations,
        core_bindings=tuple(
            item.binding
            for item in configuration.plugins
            if item.name in CORE_PLUGINS and item.binding is not None
        ),
    )
    if (
        configuration.lineage != lineage.revisions
        or configuration
        != resolve_inference_configuration(
            tx,
            lineage,
            defaults=defaults,
            input_message_id=data.invocation.input_message_id,
        )
    ):
        raise ValueError("The configuration does not resolve its actual lineage")
    return endpoint_id


__all__ = ["admission_commands", "resolve_inference_configuration"]
