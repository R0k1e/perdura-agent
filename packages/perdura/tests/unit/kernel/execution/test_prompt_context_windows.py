"""Mailbox projection budget, media pressure, and stable-prefix behavior.

Covers AGENT-PROMPT-SALVAGE-007, -008 and -017 against the current public
Prompt, Message-projection and compaction boundaries.
"""

from __future__ import annotations

from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
)
from perdura.abi.plugin.media_models import MediaDisplayIntent, MediaInputRef
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.work.messages import WORK_COMPLETED, WORK_STARTED
from perdura.kernel.context.work.models import WorkCompleted, WorkStarted
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    render_variables_section,
)
from perdura.kernel.execution.variable_memory import OVERSIZED_RESIDENT_VARIABLE_BYTES
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    WorkItemId,
)
from pydantic import BaseModel

# Sections are identified by `kind`, never by their rendered header: a
# contribution's rendered title is its declared title alone (no owner). The
# tuple is ordered definition sections first, so the segment a section lands
# in and the position it renders at are one fact rather than two.


def _posted(message_id: str, text: str, *, sender: str, channel: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:mailbox"),
            ),
            at=OccurredAt(1.0),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId(channel),
            sender_endpoint_id=EndpointId(sender),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
            attachments=(),
        ),
    )


def _work_message(message_id: str, work_item_id: str, *, started: bool) -> Message:
    name = WORK_STARTED if started else WORK_COMPLETED
    data: BaseModel = (
        WorkStarted(work_item_id=WorkItemId(work_item_id))
        if started
        else WorkCompleted(work_item_id=WorkItemId(work_item_id))
    )
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:work"),
            ),
            at=OccurredAt(1.0),
        ),
        data=data,
    )


def _view(messages: tuple[Message, ...]) -> AgentViewContext:
    del messages
    return AgentViewContext()


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-007: mailbox structured projection and budget
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-008: media redaction and context pressure
# ---------------------------------------------------------------------------


def test_a_media_input_reference_carries_metadata_not_bytes() -> None:
    reference = MediaInputRef(
        path="workspace/scan.pdf",
        filename="scan.pdf",
        media_type="application/pdf",
        sha256="a" * 64,
        source_path="workspace/scan.pdf",
        page=2,
        page_count=7,
        display_intent=MediaDisplayIntent.AUTO,
    )
    assert reference.page == 2
    assert reference.page_count == 7
    assert reference.path == "workspace/scan.pdf"
    assert reference.sha256 == "a" * 64
    with_embedded_body = MediaInputRef.model_validate(
        {**reference.model_dump(mode="python"), "bytes": b"embedded media payload"}
    )
    assert with_embedded_body.model_dump(mode="json") == reference.model_dump(
        mode="json"
    )


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-017: stable prefix properties
# ---------------------------------------------------------------------------


def _variable(
    public_path: str,
    *,
    excerpt: str,
    estimated_bytes: int = 64,
    value_type: str = "str",
) -> AgentDataPlaneVariable:
    return AgentDataPlaneVariable(
        public_path=public_path,
        value_type=value_type,
        bounded_value_excerpt=excerpt,
        estimated_bytes=estimated_bytes,
    )


def test_render_variables_section_has_no_aggregate_byte_lines() -> None:
    """VARS-NOISE-001, kept: no aggregate byte line precedes a variable row.
    NAMESPACE-FLAT-002 additionally fixes the row's own shape as PEP 526."""

    observation = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(_variable("me.context.args", excerpt="{}", value_type="dict"),),
        variable_memory_total_bytes=64,
    )

    rendered = render_variables_section(observation)

    assert rendered == "me.context.args: dict = {}"


def test_render_variables_section_marks_the_oversized_variable() -> None:
    """NAMESPACE-FLAT-003: an over-limit resident value carries the marker
    `# over soft limit` and no advice, at the same threshold
    (OVERSIZED_RESIDENT_VARIABLE_BYTES); a variable below the threshold
    carries no marker. What to do about it is the same on every occurrence,
    so it is a rule and lives in the static instruction."""

    observation = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            _variable(
                "report_text",
                excerpt="<...>",
                estimated_bytes=OVERSIZED_RESIDENT_VARIABLE_BYTES,
            ),
            _variable(
                "cursor",
                excerpt="200",
                estimated_bytes=OVERSIZED_RESIDENT_VARIABLE_BYTES - 1,
            ),
        ),
        variable_memory_total_bytes=2 * OVERSIZED_RESIDENT_VARIABLE_BYTES,
    )

    rendered = render_variables_section(observation)
    lines = rendered.splitlines()

    assert lines[0] == "report_text: str = <...>  # over soft limit"
    assert lines[1] == "cursor: str = 200"
