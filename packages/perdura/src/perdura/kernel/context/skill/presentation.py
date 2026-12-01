"""What a Task reads when its own Skill set changes, and that the change wakes it.

A Skill's instructions enter the next Step's [Instructions], so a Task that
activates or deactivates a Skill and then parks has changed what its next Step
reads. The fact is delivered to its own Run as one small mailbox item, and the
delivery is a wake: the Task is never parked on a change nothing else will
report.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessagePresentation,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OwnRunAudience,
    WakeAlways,
)
from perdura.kernel.context.skill.commands import (
    RUN_SKILL_ACTIVATED,
    RunSkillActivated,
    RunSkillDeactivated,
)
from pydantic import BaseModel, ConfigDict

SKILL_CHANGE_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    wake=WakeAlways(),
)


class _SkillChangeData(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    skill: str
    state: str


class SkillChangePresentation:
    """One item: which Skill changed and whether it is now active."""

    def __call__(
        self, message: Message, context: AgentViewContext
    ) -> AgentVisibleMessageProjection:
        del context
        activated = message.meta.name == RUN_SKILL_ACTIVATED
        change = revalidate_closed_frozen_model(
            message.data,
            model_type=RunSkillActivated if activated else RunSkillDeactivated,
            location="SkillChangePresentation.payload",
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(
                _SkillChangeData(
                    skill=change.name,
                    state="active" if activated else "inactive",
                )
            )
        )


def skill_change_presentation() -> MessagePresentation:
    return MessagePresentation(projector=SkillChangePresentation())
