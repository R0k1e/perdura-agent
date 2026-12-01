"""Agent-visible projection for one `show(value)` observation."""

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
    OperationOriginRunAudience,
    WakeNever,
)
from perdura.abi.plugin.observation_shown import OBSERVATION_SHOWN, ObservationShownFact
from perdura.abi.plugin.show_guide import truncated_show_guide
from pydantic import BaseModel, ConfigDict

OBSERVATION_SHOWN_VISIBILITY = MessageVisibility(
    audience=OperationOriginRunAudience(operation_field="operation_id"),
    wake=WakeNever(),
)


class ObservationShownPresentation:
    """Project one contiguous page; the canonical Message keeps full text."""

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        fact = revalidate_closed_frozen_model(
            message.data,
            model_type=ObservationShownFact,
            location="ObservationShownPresentation.payload",
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(
                _ObservationShownData(
                    source_name=fact.source_name,
                    text=fact.text[fact.offset : fact.next_offset],
                    offset=fact.offset,
                    limit=fact.limit,
                    total=fact.total,
                    truncated=fact.truncated,
                    next_offset=fact.next_offset,
                )
            )
        )


class _ObservationShownData(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_name: str | None = None
    text: str
    offset: int
    limit: int
    total: int
    truncated: bool
    next_offset: int | None


def observation_shown_presentation() -> MessagePresentation:
    return MessagePresentation(projector=ObservationShownPresentation())


__all__ = [
    "OBSERVATION_SHOWN",
    "OBSERVATION_SHOWN_VISIBILITY",
    "ObservationShownPresentation",
    "observation_shown_presentation",
]


def observation_shown_guide(
    message: Message, context: AgentViewContext
) -> tuple[str, ...]:
    del context
    fact = revalidate_closed_frozen_model(
        message.data,
        model_type=ObservationShownFact,
        location="observation_shown_guide.payload",
    )
    return truncated_show_guide(truncated=fact.truncated, file=False)
