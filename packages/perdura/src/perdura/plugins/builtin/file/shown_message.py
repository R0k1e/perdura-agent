"""Agent-visible projection for one `file.show` media-detection fact.

The Message itself and its shared payload are declared in
`perdura.abi.plugin.file_shown`, since the Job-actor Command that commits it
(`perdura.kernel.execution.file_shown_messages`) and this presentation both read that
one contract. This module owns only the projection to the Agent's mailbox,
mirroring `perdura.plugins.builtin.im.setup_session_settled_message`'s shape for
one fixed, non-plugin-parametrized Message name -- the first presentation in
this codebase to populate `AgentVisibleMessage.media`.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessagePresentation,
    MessagePresentationRegistration,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OperationOriginRunAudience,
    WakeAlways,
)
from perdura.abi.plugin.file_shown import (
    FILE_SHOWN,
    FileShownFact,
    media_ref_for_file_shown,
)
from perdura.abi.plugin.show_guide import truncated_show_guide
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel, ConfigDict


class FileShownPresentation:
    """Pure exact presentation for the one file-shown fact -- media or text.

    A media fact's `MediaRefBlock` fields are copied verbatim from the
    recorded `FileShownFact` -- never re-derived, re-detected, or guessed
    here.
    A text fact's `text` field is rendered into the Message's own ordinary
    `data`/mailbox text, the same `project(data)` path every other Message
    family uses -- not `media`, since shown text is not a neutral media
    block (`SHOW-TEXT-AUTH-004`).
    """

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        fact = revalidate_closed_frozen_model(
            message.data,
            model_type=FileShownFact,
            location="FileShownPresentation.payload",
        )
        if fact.text is not None:
            if fact.offset is None or fact.limit is None or fact.total is None:
                raise ValueError(
                    "FileShownPresentation: text fact is missing page metadata"
                )
            return AgentVisibleMessageProjection(
                data=normalize_agent_visible_data(
                    _FileShownTextData(
                        shown=f"{fact.filename} ({fact.media_type})",
                        path=fact.path,
                        text=fact.text,
                        offset=fact.offset,
                        limit=fact.limit,
                        total=fact.total,
                        truncated=fact.truncated,
                        next_offset=fact.next_offset,
                    )
                ),
                media=(),
            )
        media = media_ref_for_file_shown(fact)
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(
                _FileShownData(shown=f"{fact.filename} ({fact.media_type})")
            ),
            media=() if media is None else (media,),
        )


class _FileShownData(BaseModel):
    """The one readable field the Agent sees alongside the attached media."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    shown: str


class _FileShownTextData(BaseModel):
    """The readable fields the Agent sees for a shown text fact -- no
    attached media, since text is not a neutral media block.

    `path` is what lets the observation block label itself with the file and
    render the exact call that reads on from where its page stopped, from
    this message's own data rather than from a second lookup.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    shown: str
    path: str
    text: str
    offset: int
    limit: int
    total: int
    truncated: bool
    next_offset: int | None


def _no_state_authority(state: BaseModel, message: Message) -> BaseModel:
    """A shown-media fact owns no durable reducer state."""

    del message
    return state


def build_file_shown_definition(*, scope: MessageScope) -> MessageDefinition:
    """Build the one exact file-shown media fact definition."""

    return MessageDefinition(
        name=FILE_SHOWN,
        scope=scope,
        payload=FileShownFact,
        schema_version=SchemaVersion(1),
        reducer=_no_state_authority,
    )


def build_file_shown_presentation_registration() -> MessagePresentationRegistration:
    return MessagePresentationRegistration(
        target=FILE_SHOWN,
        presentation=MessagePresentation(projector=FileShownPresentation()),
        visibility=MessageVisibility(
            audience=OperationOriginRunAudience(operation_field="operation_id"),
            wake=WakeAlways(),
        ),
    )


__all__ = [
    "FileShownPresentation",
    "build_file_shown_definition",
    "build_file_shown_presentation_registration",
]


def file_shown_guide(message: Message, context: AgentViewContext) -> tuple[str, ...]:
    del context
    fact = revalidate_closed_frozen_model(
        message.data, model_type=FileShownFact, location="file_shown_guide.payload"
    )
    return truncated_show_guide(truncated=fact.truncated, file=True)
