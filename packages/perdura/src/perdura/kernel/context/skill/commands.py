"""Context commands change the Skills an Inference works with."""

from collections.abc import Callable
from enum import StrEnum

from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field

type SkillAvailability = Callable[[ResolvedContext, PluginName, str], bool]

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
