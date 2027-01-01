"""Explicit export publication and shallow links over the existing Resource CAS."""

from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    ExportId,
    MessageId,
    OccurredAt,
    ResourceId,
)
from pydantic import BaseModel, ConfigDict, Field

PUBLISH_CONTEXT_EXPORT = CommandName("context.publish_export")
ATTACH_CONTEXT_REFERENCE = CommandName("context.attach_reference")
UNLINK_CONTEXT_REFERENCE = CommandName("context.unlink_reference")
CONTEXT_RESOURCE_EXPORTED = parse_message_name("context.resource_exported")
CONTEXT_REFERENCE_ATTACHED = parse_message_name("context.reference_attached")
CONTEXT_REFERENCE_UNLINKED = parse_message_name("context.reference_unlinked")


class ContextResourceExported(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    export_id: ExportId
    resource_id: ResourceId
    label: str = Field(min_length=1)


class PublishContextExport(ContextResourceExported):
    expected_version: MessageId | None
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class AttachContextReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    reference: ReferenceRecord
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ContextReferenceUnlinked(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    reference_id: MessageId


class UnlinkContextReference(ContextReferenceUnlinked):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
