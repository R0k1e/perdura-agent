"""An observation body is rendered once and never changed while its turn is retained.

Stdout/`show` produced in Step N cannot appear on Step N (the code has not
run yet). They are rendered in full on the first Step that can see them and
every later request that retains that turn carries the same bytes, whatever
the body's size (OBS-001, an-observation-is-never-rewritten). A snapshot
recorded at contract version 16 or earlier still folds to a ledger pointer from
Step N+2, so its Full Context is what the Provider received (OBS-003).
"""

from __future__ import annotations

from helpers.long_context_history import LONG_CONTEXT_ID
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import DurableCommunicationMessageProjection
from perdura.kernel.execution.agent_observation_rendering import render_observations
from perdura.primitive.identities import (
    MessageId,
    RuntimeComponentId,
    StepSeq,
)


def _context(message_id: str) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Do the work.",),
            capabilities=(
                AgentCapability(kind="module", name="context", description="Context."),
            ),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=LONG_CONTEXT_ID,
                instructions="Preserve the recorded observations",
            ),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=AgentVisibleMessageMeta(
                    message_id=MessageId(message_id),
                    name=parse_message_name("communication.message_posted"),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test:observation-lifetime"),
                    ),
                    authority=MessageAuthority.RUNTIME,
                    at="1970-01-01T00:00:01+00:00",
                ),
                data=DurableCommunicationMessageProjection(
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text=message_id
                    ),
                    attachments=(),
                    parent_preview=None,
                ),
                guide=("read",),
            ),
        ),
    )


def _reports(*messages: AgentVisibleMessage) -> AgentContext:
    return _context("observation-render").model_copy(
        update={"visible_messages": messages}
    )


def _observation_message(name: str, data: dict[str, object]) -> AgentVisibleMessage:
    base = _context("observation-render").visible_messages[0]
    return base.model_copy(
        update={
            "meta": base.meta.model_copy(update={"name": parse_message_name(name)}),
            "data": data,
        }
    )


def test_a_first_showing_preserves_its_body_and_supplied_guide() -> None:
    """OBS-002: preserve the body and the message's supplied guide."""

    rendered = render_observations(
        _reports(
            _observation_message("step.report", {"text": "printed-now"}),
            _observation_message(
                "observation.show",
                {
                    "text": "shown-now",
                    "offset": 0,
                    "limit": 9,
                    "total": 9,
                    "truncated": False,
                    "next_offset": None,
                },
            ),
        ),
        step_index=StepSeq(4),
    )

    assert rendered.text == (
        "[Observations] Step=4\n\n[stdout]\nprinted-now\n\n"
        "[show] offset 0-9 of 9\nshown-now\n# guide\nread"
    )
    assert tuple(item.text for item in rendered.items) == (
        "[Observations] Step=4\n\n[stdout]\nprinted-now",
        "[show] offset 0-9 of 9\nshown-now\n# guide\nread",
    )
