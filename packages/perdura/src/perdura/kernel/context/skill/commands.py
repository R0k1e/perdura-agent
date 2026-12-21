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
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.skill import (
    ExecutionSkillPin,
    SkillLifecycle,
    SkillState,
    SkillTransitionError,
)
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
    run = state.run(change.run_id)
    existing = next(
        (item for item in run.execution_skills if item.name == change.name), None
    )
    lifecycle = SkillLifecycle(
        SkillState.ACTIVE if existing is not None else SkillState.INACTIVE
    )
    retained = tuple(item for item in run.execution_skills if item.name != change.name)
    if isinstance(change, RunSkillActivated):
        lifecycle.transition_to(SkillState.ACTIVE)
        pins = (
            *retained,
            ExecutionSkillPin(
                plugin_name=change.plugin_name,
                name=change.name,
                activation_message_id=message_id,
            ),
        )
    else:
        lifecycle.transition_to(SkillState.INACTIVE)
        pins = retained
    changed = revalidate_replaced_nodes(
        run.model_copy(
            update={"execution_skills": tuple(sorted(pins, key=lambda item: item.name))}
        ),
        previous=run,
        model_type=RunRecord,
        location="context.skill.mutation",
    )
    return state.with_execution(changed)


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
                and (run.phase not in SETTLED_RUN_PHASES or run is context.runs[-1])
                for run in context.runs
            )
        )

    def decide(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        request = require_closed_frozen_model_instance(
            data, model_type=self.input_model, location="context.skill.input"
        )
        context = _state(state)
        if isinstance(request, ActivateRunSkill) and not self.skill_is_effective(
            context.run(request.run_id).configuration, request.plugin_name, request.name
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
