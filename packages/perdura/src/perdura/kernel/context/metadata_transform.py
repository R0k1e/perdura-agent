"""Admit a goal revision once, as a mailbox item that wakes the Agent.

A title-only metadata fact stays internal. A fact that names previous_goal
is the operator's revision of the Context function text; the next prompt
reads previous_goal and goal from the gist, and later prompts do not.
"""

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    WakeAlways,
)
from perdura.kernel.context.metadata_commands import ContextMetadataChanged
from pydantic import BaseModel, ConfigDict


def _revision_fact(message: Message, *, location: str) -> ContextMetadataChanged | None:
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextMetadataChanged,
        location=location,
    )
    if payload.previous_goal is None:
        return None
    return payload


def _addresses_goal_revision(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    del context
    return _revision_fact(message, location="context.metadata.admit") is not None


CONTEXT_METADATA_CHANGED_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    admit=MessageVisibilityCondition(
        predicate=_addresses_goal_revision,
        rule=(
            "Admits the Context when this fact names the previous goal. A "
            "title-only metadata fact is display metadata and is not admitted."
        ),
    ),
    wake=WakeAlways(),
)


class GoalRevisedProjection(BaseModel):
    """The Agent-visible shape of one operator goal revision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    previous_goal: str
    goal: str


class GoalRevisedPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        fact = _revision_fact(message, location="context.metadata.projection")
        if fact is None or fact.goal is None:
            raise ValueError(
                "GoalRevisedPresentation: expected a goal revision -- "
                "CONTEXT_METADATA_CHANGED_VISIBILITY should have refused a "
                "title-only fact before this projector runs"
            )
        previous = "" if fact.previous_goal is None else fact.previous_goal
        projection = GoalRevisedProjection(previous_goal=previous, goal=fact.goal)
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(projection)
        )


__all__ = [
    "CONTEXT_METADATA_CHANGED_VISIBILITY",
    "GoalRevisedPresentation",
    "GoalRevisedProjection",
]
