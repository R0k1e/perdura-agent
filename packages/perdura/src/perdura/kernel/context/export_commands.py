"""Explicit export publication and shallow links over the existing Resource CAS."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.resource.models import ResourceExportHead
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    ExportId,
    MessageId,
    OccurredAt,
    ResourceId,
    SchemaVersion,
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


def _state(state: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.exports.state"
    )


def _publish(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=PublishContextExport, location="context.exports.publish"
    )
    context = _state(state)
    if command.context_id != context.record.context_id:
        raise ContextCommandRefused("Export publication targets another Context")
    context.resources.require(command.resource_id)
    head = next(
        (
            item
            for item in context.resources.export_heads
            if item.export_id == command.export_id
        ),
        None,
    )
    if (None if head is None else head.version) != command.expected_version:
        raise ContextCommandRefused("Export publication version is stale")
    payload = ContextResourceExported(
        context_id=command.context_id,
        export_id=command.export_id,
        resource_id=command.resource_id,
        label=command.label,
    )
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=CONTEXT_RESOURCE_EXPORTED,
                at=command.occurred_at,
                source=command.source,
            ),
            data=payload,
        ),
    )


def _reduce_export(state: BaseModel, message: Message) -> ContextState:
    context = _state(state)
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextResourceExported,
        location="context.exports.fact",
    )
    if payload.context_id != context.record.context_id:
        raise ValueError("Export fact belongs to another Context")
    context.resources.require(payload.resource_id)
    head = ResourceExportHead(
        export_id=payload.export_id, version=message.meta.id, label=payload.label
    )
    resources = context.resources.model_copy(
        update={
            "export_heads": tuple(
                sorted(
                    (
                        *(
                            item
                            for item in context.resources.export_heads
                            if item.export_id != payload.export_id
                        ),
                        head,
                    ),
                    key=lambda item: str(item.export_id),
                )
            )
        }
    )
    return context.model_copy(update={"resources": resources})


def _attach(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=AttachContextReference, location="context.reference.attach"
    )
    context = _state(state)
    if (
        command.reference.owner_context_id != context.record.context_id
        or command.reference.reference_id != command.message_id
    ):
        raise ContextCommandRefused(
            "Reference must cite its actual owning attachment fact"
        )
    if any(
        item.reference_id == command.reference.reference_id
        for item in context.references
    ):
        raise ContextCommandRefused("Reference identity is already attached")
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=CONTEXT_REFERENCE_ATTACHED,
                at=command.occurred_at,
                source=command.source,
            ),
            data=command.reference,
        ),
    )


def _reduce_attach(state: BaseModel, message: Message) -> ContextState:
    context = _state(state)
    reference = require_closed_frozen_model_instance(
        message.data, model_type=ReferenceRecord, location="context.reference.fact"
    )
    if (
        reference.owner_context_id != context.record.context_id
        or reference.reference_id != message.meta.id
    ):
        raise ValueError("Reference fact belongs to another attachment")
    if any(item.reference_id == reference.reference_id for item in context.references):
        raise ValueError("Reference fact repeats an attached identity")
    return context.model_copy(update={"references": (*context.references, reference)})


def _unlink(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=UnlinkContextReference, location="context.reference.unlink"
    )
    context = _state(state)
    if command.context_id != context.record.context_id or not any(
        item.reference_id == command.reference_id for item in context.references
    ):
        raise ContextCommandRefused("Reference is not attached to this Context")
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=CONTEXT_REFERENCE_UNLINKED,
                at=command.occurred_at,
                source=command.source,
            ),
            data=ContextReferenceUnlinked(
                context_id=command.context_id, reference_id=command.reference_id
            ),
        ),
    )


def _reduce_unlink(state: BaseModel, message: Message) -> ContextState:
    context = _state(state)
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextReferenceUnlinked,
        location="context.reference.unlinked",
    )
    if payload.context_id != context.record.context_id:
        raise ValueError("Reference unlink fact belongs to another Context")
    return context.model_copy(
        update={
            "references": tuple(
                item
                for item in context.references
                if item.reference_id != payload.reference_id
            )
        }
    )


def _open(data: BaseModel, state: BaseModel) -> bool:
    del data
    context = _state(state)
    return (
        context.record.opened_message_id is not None
        and context.record.lifecycle is ContextLifecycle.OPEN
    )


def export_command_definitions() -> tuple[CommandDefinition, ...]:
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=model,
            fingerprint_projector=default_fingerprint_projector(model),
            authorizer=_open,
            decision=decision,
            emitted_message_names=(emitted,),
        )
        for name, model, decision, emitted in (
            (
                PUBLISH_CONTEXT_EXPORT,
                PublishContextExport,
                _publish,
                CONTEXT_RESOURCE_EXPORTED,
            ),
            (
                ATTACH_CONTEXT_REFERENCE,
                AttachContextReference,
                _attach,
                CONTEXT_REFERENCE_ATTACHED,
            ),
            (
                UNLINK_CONTEXT_REFERENCE,
                UnlinkContextReference,
                _unlink,
                CONTEXT_REFERENCE_UNLINKED,
            ),
        )
    )


def export_message_definitions() -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            schema_version=SchemaVersion(1),
            payload=model,
            reducer=reducer,
        )
        for name, model, reducer in (
            (CONTEXT_RESOURCE_EXPORTED, ContextResourceExported, _reduce_export),
            (CONTEXT_REFERENCE_ATTACHED, ReferenceRecord, _reduce_attach),
            (CONTEXT_REFERENCE_UNLINKED, ContextReferenceUnlinked, _reduce_unlink),
        )
    )
