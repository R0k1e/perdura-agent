"""The retired Workspace handoff fact, kept so stored logs still decode.

Personal once posted work into a Workspace with ``workspace.handoff``, and the
result found its way back by the references the Workspace's WorkItem cited.
Delegation replaced it (``perdura.kernel.context.delegation``). Nothing writes
this fact any more; a store that holds one reads it and changes nothing.
"""

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import ContextId, MessageId, SchemaVersion
from pydantic import BaseModel, ConfigDict

WORKSPACE_HANDOFF = parse_message_name("workspace.handoff")


class WorkspaceHandoff(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    personal_context_id: ContextId
    workspace_context_id: ContextId
    dashboard_request_id: MessageId
    workspace_message_id: MessageId


def _retain_handoff(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def workspace_handoff_message() -> MessageDefinition:
    return MessageDefinition(
        name=WORKSPACE_HANDOFF,
        scope=MessageScope.CONTEXT,
        payload=WorkspaceHandoff,
        schema_version=SchemaVersion(1),
        reducer=_retain_handoff,
    )


__all__ = ["WORKSPACE_HANDOFF", "WorkspaceHandoff", "workspace_handoff_message"]
