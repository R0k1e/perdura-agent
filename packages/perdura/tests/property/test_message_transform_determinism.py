from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


def _present(
    messages: tuple[Message, ...],
    context: AgentViewContext,
) -> tuple[AgentVisibleMessageProjection, ...]:
    del context
    return tuple(
        AgentVisibleMessageProjection(data=message.data) for message in messages
    )


@given(st.lists(st.integers(), min_size=1, max_size=20))
def test_presentation_is_deterministic_for_the_same_immutable_messages(
    values: list[int],
) -> None:
    messages = tuple(
        Message(
            meta=MessageMeta(
                id=MessageId(f"message-{index}"),
                name=parse_message_name("test.visible"),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:test"),
                ),
                at=OccurredAt(float(index + 1)),
            ),
            data=_Payload(value=value),
        )
        for index, value in enumerate(values)
    )
    assert _present(messages, AgentViewContext()) == _present(
        messages,
        AgentViewContext(),
    )
