"""Context commands mutate one Run's references to effective package Skills."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.operation_source import calling_code
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.skill import (
    ExecutionSkillPin,
    SkillLifecycle,
    SkillState,
    SkillTransitionError,
)
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

type SkillAvailability = Callable[[ResolvedContext, PluginName, str], bool]

ACTIVATE_RUN_SKILL = CommandName("run.activate_skill")
DEACTIVATE_RUN_SKILL = CommandName("run.deactivate_skill")
RUN_SKILL_ACTIVATED = parse_message_name("run.skill_activated")
RUN_SKILL_DEACTIVATED = parse_message_name("run.skill_deactivated")
ACTIVATE_INFERENCE_SKILL = CommandName("context.activate_inference_skill")
DEACTIVATE_INFERENCE_SKILL = CommandName("context.deactivate_inference_skill")
INFERENCE_SKILL_ACTIVATED = parse_message_name("context.inference_skill_activated")
INFERENCE_SKILL_DEACTIVATED = parse_message_name("context.inference_skill_deactivated")


class RunSkillRefusalReason(StrEnum):
    ALREADY_ACTIVE = "already_active"
    NOT_ACTIVE = "not_active"
    NOT_EFFECTIVE = "not_effective"


class RunSkillRefused(ContextCommandRefused):
    """A Run Skill Command the Skill lifecycle or frozen package refuses."""

    def __init__(self, reason: RunSkillRefusalReason, name: str) -> None:
        super().__init__(
            f"Run Skill command refused; reason={reason.value} name={name}"
        )
        self.reason = reason
        self.name = name


class RunSkillChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    name: str = Field(min_length=1)


class RunSkillActivated(RunSkillChange):
    plugin_name: PluginName


class RunSkillDeactivated(RunSkillChange):
    pass


class ActivateRunSkill(RunSkillActivated):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class DeactivateRunSkill(RunSkillDeactivated):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class InferenceSkillChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    inference_id: OperationId
    operation_id: OperationId
    claim_id: MessageId
    name: str = Field(min_length=1)


class InferenceSkillActivated(InferenceSkillChange):
    plugin_name: PluginName


class InferenceSkillDeactivated(InferenceSkillChange):
    pass


class ActivateInferenceSkill(InferenceSkillActivated):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class DeactivateInferenceSkill(InferenceSkillDeactivated):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="context.skill.state"
    )


def _apply(
    state: ContextState,
    change: RunSkillActivated | RunSkillDeactivated,
    message_id: MessageId,
) -> ContextState:
    if change.context_id != state.record.context_id:
        raise ValueError("Skill mutation targets another Context")
    run = run_by_id(state, change.run_id)
    pins = _changed_pins(run.execution_skills, change, message_id)
    changed = revalidate_replaced_nodes(
        run.model_copy(update={"execution_skills": pins}),
        previous=run,
        model_type=RunRecord,
        location="context.skill.mutation",
    )
    return state.with_execution(changed)


def _changed_pins(
    pins: tuple[ExecutionSkillPin, ...],
    change: RunSkillActivated
    | RunSkillDeactivated
    | InferenceSkillActivated
    | InferenceSkillDeactivated,
    message_id: MessageId,
) -> tuple[ExecutionSkillPin, ...]:
    active = any(item.name == change.name for item in pins)
    lifecycle = SkillLifecycle(SkillState.ACTIVE if active else SkillState.INACTIVE)
    retained = tuple(item for item in pins if item.name != change.name)
    if isinstance(change, (RunSkillActivated, InferenceSkillActivated)):
        lifecycle.transition_to(SkillState.ACTIVE)
        retained = (
            *retained,
            ExecutionSkillPin(
                plugin_name=change.plugin_name,
                name=change.name,
                activation_message_id=message_id,
            ),
        )
    else:
        lifecycle.transition_to(SkillState.INACTIVE)
    return tuple(sorted(retained, key=lambda item: item.name))


def _native_authorized(state: ContextState, change: InferenceSkillChange) -> bool:
    if (
        change.context_id != state.record.context_id
        or state.record.opened_message_id is None
        or state.record.lifecycle is not ContextLifecycle.OPEN
        or not state.code_runs.admissions
        or state.code_runs.admissions[-1].origin.operation_id != change.inference_id
    ):
        return False
    operation = state.current_operations.get(change.operation_id)
    if operation is None:
        return False
    claim = calling_code(state, operation)
    expected = (
        "skill_activate"
        if isinstance(change, InferenceSkillActivated)
        else "skill_deactivate"
    )
    arguments = operation.request.arguments
    return (
        claim is not None
        and claim.claim_id == change.claim_id
        and str(operation.request.name) == expected
        and isinstance(arguments, dict)
        and arguments.get("name") == change.name
    )


def _apply_inference(
    state: ContextState,
    change: InferenceSkillActivated | InferenceSkillDeactivated,
    message_id: MessageId,
) -> ContextState:
    if not _native_authorized(state, change):
        raise ValueError(
            "Skill mutation requires its latest Inference and actual CodeRun call"
        )
    admission = state.code_runs.admissions[-1]
    pins = _changed_pins(admission.effective_skills, change, message_id)
    return state.model_copy(
        update={
            "code_runs": state.code_runs.with_inference_skills(
                change.inference_id, pins
            )
        }
    )


@dataclass(frozen=True)
class _SkillMutation:
    command_name: CommandName
    input_model: type[ActivateRunSkill] | type[DeactivateRunSkill]
    message_name: MessageName
    payload_model: type[RunSkillActivated] | type[RunSkillDeactivated]
    skill_is_effective: SkillAvailability

    def authorize(self, data: BaseModel, state: BaseModel) -> bool:
        request = require_closed_frozen_model_instance(
            data, model_type=self.input_model, location="context.skill.input"
        )
        context = _state(state)
        return (
            request.context_id == context.record.context_id
            and context.record.opened_message_id is not None
            and context.record.lifecycle is ContextLifecycle.OPEN
            and any(
                run.invocation.run_id == request.run_id
                # The next Run continues the Skills of the latest one, so code
                # between two Runs changes them there.
                and (
                    run.phase not in SETTLED_RUN_PHASES
                    or run is legacy_runs.retained_runs(context)[-1]
                )
                for run in legacy_runs.retained_runs(context)
            )
        )

    def decide(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        request = require_closed_frozen_model_instance(
            data, model_type=self.input_model, location="context.skill.input"
        )
        context = _state(state)
        if isinstance(request, ActivateRunSkill) and not self.skill_is_effective(
            run_by_id(context, request.run_id).configuration,
            request.plugin_name,
            request.name,
        ):
            raise RunSkillRefused(RunSkillRefusalReason.NOT_EFFECTIVE, request.name)
        payload = self.payload_model.model_validate(
            request.model_dump(
                mode="python", exclude={"message_id", "occurred_at", "source"}
            )
        )
        try:
            _apply(context, payload, request.message_id)
        except SkillTransitionError as error:
            raise RunSkillRefused(
                RunSkillRefusalReason.ALREADY_ACTIVE
                if isinstance(payload, RunSkillActivated)
                else RunSkillRefusalReason.NOT_ACTIVE,
                request.name,
            ) from error
        return (
            Message(
                meta=MessageMeta(
                    id=request.message_id,
                    name=self.message_name,
                    at=request.occurred_at,
                    source=request.source,
                ),
                data=payload,
            ),
        )


def skill_command_definitions(
    *, skill_is_effective: SkillAvailability
) -> tuple[CommandDefinition, ...]:
    mutations = (
        _SkillMutation(
            ACTIVATE_RUN_SKILL,
            ActivateRunSkill,
            RUN_SKILL_ACTIVATED,
            RunSkillActivated,
            skill_is_effective,
        ),
        _SkillMutation(
            DEACTIVATE_RUN_SKILL,
            DeactivateRunSkill,
            RUN_SKILL_DEACTIVATED,
            RunSkillDeactivated,
            skill_is_effective,
        ),
    )
    return tuple(
        CommandDefinition(
            name=item.command_name,
            actor_scope=ActorScope.CONTEXT,
            input_model=item.input_model,
            fingerprint_projector=default_fingerprint_projector(item.input_model),
            authorizer=item.authorize,
            decision=item.decide,
            emitted_message_names=(item.message_name,),
        )
        for item in mutations
    )


def _activated(state: BaseModel, message: Message) -> BaseModel:
    if message.meta.name != RUN_SKILL_ACTIVATED:
        raise ValueError("Skill activation reducer received another fact")
    return _apply(
        _state(state),
        require_closed_frozen_model_instance(
            message.data,
            model_type=RunSkillActivated,
            location="context.skill.activated",
        ),
        message.meta.id,
    )


def _deactivated(state: BaseModel, message: Message) -> BaseModel:
    if message.meta.name != RUN_SKILL_DEACTIVATED:
        raise ValueError("Skill deactivation reducer received another fact")
    return _apply(
        _state(state),
        require_closed_frozen_model_instance(
            message.data,
            model_type=RunSkillDeactivated,
            location="context.skill.deactivated",
        ),
        message.meta.id,
    )


def skill_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=RUN_SKILL_ACTIVATED,
            scope=MessageScope.CONTEXT,
            payload=RunSkillActivated,
            schema_version=SchemaVersion(1),
            reducer=_activated,
        ),
        MessageDefinition(
            name=RUN_SKILL_DEACTIVATED,
            scope=MessageScope.CONTEXT,
            payload=RunSkillDeactivated,
            schema_version=SchemaVersion(1),
            reducer=_deactivated,
        ),
    )


@dataclass(frozen=True)
class _InferenceSkillMutation:
    command_name: CommandName
    input_model: type[ActivateInferenceSkill] | type[DeactivateInferenceSkill]
    message_name: MessageName
    payload_model: type[InferenceSkillActivated] | type[InferenceSkillDeactivated]
    skill_is_effective: SkillAvailability

    def authorize(self, data: BaseModel, state: BaseModel) -> bool:
        request = require_closed_frozen_model_instance(
            data, model_type=self.input_model, location="context.inference_skill.input"
        )
        return _native_authorized(_state(state), request)

    def decide(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        request = require_closed_frozen_model_instance(
            data, model_type=self.input_model, location="context.inference_skill.input"
        )
        context = _state(state)
        if not _native_authorized(context, request):
            raise ContextCommandRefused(
                "Skill mutation requires its actual CodeRun call"
            )
        admission = context.code_runs.admissions[-1]
        if isinstance(request, ActivateInferenceSkill) and not self.skill_is_effective(
            context.inference_configuration(admission.configuration_ref.sha256),
            request.plugin_name,
            request.name,
        ):
            raise RunSkillRefused(RunSkillRefusalReason.NOT_EFFECTIVE, request.name)
        payload = self.payload_model.model_validate(
            request.model_dump(
                mode="python", exclude={"message_id", "occurred_at", "source"}
            )
        )
        try:
            _apply_inference(context, payload, request.message_id)
        except SkillTransitionError as error:
            raise RunSkillRefused(
                RunSkillRefusalReason.ALREADY_ACTIVE
                if isinstance(payload, InferenceSkillActivated)
                else RunSkillRefusalReason.NOT_ACTIVE,
                request.name,
            ) from error
        return (
            Message(
                meta=MessageMeta(
                    id=request.message_id,
                    name=self.message_name,
                    at=request.occurred_at,
                    source=request.source,
                ),
                data=payload,
            ),
        )


def inference_skill_command_definitions(
    *, skill_is_effective: SkillAvailability
) -> tuple[CommandDefinition, ...]:
    mutations = (
        _InferenceSkillMutation(
            ACTIVATE_INFERENCE_SKILL,
            ActivateInferenceSkill,
            INFERENCE_SKILL_ACTIVATED,
            InferenceSkillActivated,
            skill_is_effective,
        ),
        _InferenceSkillMutation(
            DEACTIVATE_INFERENCE_SKILL,
            DeactivateInferenceSkill,
            INFERENCE_SKILL_DEACTIVATED,
            InferenceSkillDeactivated,
            skill_is_effective,
        ),
    )
    return tuple(
        CommandDefinition(
            name=item.command_name,
            actor_scope=ActorScope.CONTEXT,
            input_model=item.input_model,
            fingerprint_projector=default_fingerprint_projector(item.input_model),
            authorizer=item.authorize,
            decision=item.decide,
            emitted_message_names=(item.message_name,),
        )
        for item in mutations
    )


def _inference_activated(state: BaseModel, message: Message) -> BaseModel:
    if message.meta.name != INFERENCE_SKILL_ACTIVATED:
        raise ValueError("Inference Skill activation reducer received another fact")
    return _apply_inference(
        _state(state),
        require_closed_frozen_model_instance(
            message.data,
            model_type=InferenceSkillActivated,
            location="context.inference_skill.activated",
        ),
        message.meta.id,
    )


def _inference_deactivated(state: BaseModel, message: Message) -> BaseModel:
    if message.meta.name != INFERENCE_SKILL_DEACTIVATED:
        raise ValueError("Inference Skill deactivation reducer received another fact")
    return _apply_inference(
        _state(state),
        require_closed_frozen_model_instance(
            message.data,
            model_type=InferenceSkillDeactivated,
            location="context.inference_skill.deactivated",
        ),
        message.meta.id,
    )


def inference_skill_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=INFERENCE_SKILL_ACTIVATED,
            scope=MessageScope.CONTEXT,
            payload=InferenceSkillActivated,
            schema_version=SchemaVersion(1),
            reducer=_inference_activated,
        ),
        MessageDefinition(
            name=INFERENCE_SKILL_DEACTIVATED,
            scope=MessageScope.CONTEXT,
            payload=InferenceSkillDeactivated,
            schema_version=SchemaVersion(1),
            reducer=_inference_deactivated,
        ),
    )
