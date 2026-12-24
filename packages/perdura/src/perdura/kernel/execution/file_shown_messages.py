"""The one Command that commits a `file.show` media-detection fact.

`FileResource.handle_show` (`perdura.plugins.builtin.file.driver`) detects a
shown source's media type, sha256, and page metadata synchronously inside a
kernel-op handler, the same execution shape `TaskOwnedOperationExecutor.
submit_outbound_email` already commits Commands from
(`perdura.infra.runtime.execution.task_owned_operation_executor`). This Command
is the sole authority that turns one detected `FileShownFact` into the one
canonical `plugin.tool-file.shown` Message the file plugin's own `MessagePresentation`
projects into the Agent's mailbox. It owns no durable Context state: the fact is
a Run-owned observation, mirroring the no-state-authority reducer
`plugin.<name>.tool_result` already uses (`perdura.abi.plugin.tool_result`).
"""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_visibility import MessageVisibility, WakeAlways
from perdura.abi.plugin.file_shown import FILE_SHOWN, FileShownFact
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict

SHOW_FILE_SHOWN = CommandName("file.show.publish_shown")

_SOURCE_COMPONENT_ID = RuntimeComponentId("actor:context:file-shown")


class PublishFileShown(BaseModel):
    """Commit one detected `file.show` media fact as a canonical Message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fact: FileShownFact
    message_id: MessageId
    occurred_at: OccurredAt


def _authorize_publish_file_shown(data: BaseModel, state: BaseModel) -> bool:
    """A detected media fact is an operation-owned observation; no approval gate applies."""

    del data, state
    return True


def _decide_publish_file_shown(
    data: BaseModel,
    state: BaseModel,
) -> tuple[Message, ...]:
    del state
    command = require_closed_frozen_model_instance(
        data,
        model_type=PublishFileShown,
        location="file_shown_messages.decide_publish_file_shown.data",
    )
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=FILE_SHOWN,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=_SOURCE_COMPONENT_ID,
                ),
                at=command.occurred_at,
            ),
            data=command.fact,
        ),
    )


def file_shown_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=SHOW_FILE_SHOWN,
            actor_scope=ActorScope.CONTEXT,
            input_model=PublishFileShown,
            fingerprint_projector=default_fingerprint_projector(PublishFileShown),
            authorizer=_authorize_publish_file_shown,
            decision=_decide_publish_file_shown,
            emitted_message_names=(FILE_SHOWN,),
        ),
    )


FILE_SHOWN_VISIBILITY = MessageVisibility(inbox=False, wake=WakeAlways())


def _keeps_state(state: BaseModel, message: Message) -> BaseModel:
    """A shown-media fact owns no durable reducer state."""

    del message
    return state


def file_shown_message_definition() -> MessageDefinition:
    return MessageDefinition(
        name=FILE_SHOWN,
        scope=MessageScope.CONTEXT,
        payload=FileShownFact,
        schema_version=SchemaVersion(1),
        reducer=_keeps_state,
    )


__all__ = [
    "FILE_SHOWN_VISIBILITY",
    "SHOW_FILE_SHOWN",
    "PublishFileShown",
    "file_shown_command_definitions",
    "file_shown_message_definition",
]
