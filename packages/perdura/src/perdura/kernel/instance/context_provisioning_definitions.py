"""Context provisioning declarations on the existing Instance command authority."""

from __future__ import annotations

from perdura.abi.context import validate_context_instructions
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.context_provisioning import (
    ContextProvisioningIntent,
    acknowledge_context_ready,
    admit_context_intent,
    mark_contexts_deleted,
    mark_contexts_deleting,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    FingerprintProjector,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.message_tombstone import MessageTombstone
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict

PROVISION_CONTEXT = CommandName("instance.provision_context")
ACKNOWLEDGE_CONTEXT = CommandName("instance.acknowledge_context")
MARK_CONTEXTS_DELETING = CommandName("instance.mark_contexts_deleting")
MARK_CONTEXTS_DELETED = CommandName("instance.mark_contexts_deleted")
CONTEXT_PROVISIONING = parse_message_name("instance.context_provisioning")
CONTEXT_READY = parse_message_name("instance.context_ready")
CONTEXTS_DELETING = parse_message_name("instance.contexts_deleting")
CONTEXTS_DELETED = parse_message_name("instance.contexts_deleted")
CONTEXT_TOMBSTONE = parse_message_name("instance.context_tombstone")


class ProvisionContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    intent: ContextProvisioningIntent
    message_id: MessageId
    occurred_at: OccurredAt


class ContextReadyAcknowledged(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    provisioning_message_id: MessageId
    opened_message_id: MessageId


class AcknowledgeContext(ContextReadyAcknowledged):
    message_id: MessageId
    occurred_at: OccurredAt


class ContextsDeletionMarked(BaseModel):
    """One whole subtree, root first, is being deleted."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_ids: tuple[ContextId, ...]


class MarkContextsDeleting(ContextsDeletionMarked):
    message_id: MessageId
    occurred_at: OccurredAt


class ContextsDeleted(ContextsDeletionMarked):
    """The subtree's roots are removed; its entries are now tombstones."""

    deleted_at: OccurredAt


class MarkContextsDeleted(ContextsDeletionMarked):
    message_id: MessageId
    occurred_at: OccurredAt


class ContextTombstoned(BaseModel):
    """What a deleted Context's provisioning Message is replaced by."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    deleted_at: OccurredAt


def _provision(data: BaseModel) -> ProvisionContext:
    return require_closed_frozen_model_instance(
        data, model_type=ProvisionContext, location="Context provisioning input"
    )


def _acknowledge(data: BaseModel) -> AcknowledgeContext:
    return require_closed_frozen_model_instance(
        data, model_type=AcknowledgeContext, location="Context readiness input"
    )


def _state(state: BaseModel) -> InstanceState:
    return require_closed_frozen_model_instance(
        state, model_type=InstanceState, location="Context directory owner"
    )


def _authorize_provision(data: BaseModel, state: BaseModel) -> bool:
    _provision(data)
    _state(state)
    return True


def _authorize_acknowledgement(data: BaseModel, state: BaseModel) -> bool:
    _acknowledge(data)
    _state(state)
    return True


def _ack_payload(command: AcknowledgeContext) -> ContextReadyAcknowledged:
    return ContextReadyAcknowledged(
        context_id=command.context_id,
        provisioning_message_id=command.provisioning_message_id,
        opened_message_id=command.opened_message_id,
    )


def _decide_provision(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _provision(data)
    validate_context_instructions(command.intent.instructions)
    directory = _state(state).contexts
    resulting = admit_context_intent(directory, command.intent, command.message_id)
    if resulting is directory:
        raise ValueError(
            "Provisioning operation already has a committed intent; use its receipt"
        )
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=CONTEXT_PROVISIONING,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("instance:context-provisioning"),
                ),
                at=command.occurred_at,
            ),
            data=command.intent,
        ),
    )


def _decide_acknowledgement(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _acknowledge(data)
    directory = _state(state).contexts
    resulting = acknowledge_context_ready(
        directory,
        command.context_id,
        command.provisioning_message_id,
        command.opened_message_id,
    )
    if resulting is directory:
        raise ValueError(
            "Context readiness already has a committed acknowledgement; use its receipt"
        )
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=CONTEXT_READY,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("instance:context-provisioning"),
                ),
                at=command.occurred_at,
            ),
            data=_ack_payload(command),
        ),
    )


def _reduce_provision(state: BaseModel, message: Message) -> BaseModel:
    current = _state(state)
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextProvisioningIntent,
        location="Context provisioning fact",
    )
    directory = admit_context_intent(current.contexts, payload, message.meta.id)
    return current.model_copy(update={"contexts": directory})


def _reduce_acknowledgement(state: BaseModel, message: Message) -> BaseModel:
    current = _state(state)
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextReadyAcknowledged,
        location="Context readiness fact",
    )
    directory = acknowledge_context_ready(
        current.contexts,
        payload.context_id,
        payload.provisioning_message_id,
        payload.opened_message_id,
    )
    return current.model_copy(update={"contexts": directory})


def _deleting(data: BaseModel) -> MarkContextsDeleting:
    return require_closed_frozen_model_instance(
        data, model_type=MarkContextsDeleting, location="Context deletion input"
    )


def _deleted(data: BaseModel) -> MarkContextsDeleted:
    return require_closed_frozen_model_instance(
        data, model_type=MarkContextsDeleted, location="Context deleted input"
    )


def _deletion_source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("instance:context-deletion"),
    )


def _authorize_deleting(data: BaseModel, state: BaseModel) -> bool:
    _deleting(data)
    _state(state)
    return True


def _authorize_deleted(data: BaseModel, state: BaseModel) -> bool:
    _deleted(data)
    _state(state)
    return True


def _decide_deleting(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _deleting(data)
    directory = _state(state).contexts
    if mark_contexts_deleting(directory, command.context_ids) is directory:
        raise ValueError("The subtree is already marked deleting; use its receipt")
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=CONTEXTS_DELETING,
                source=_deletion_source(),
                at=command.occurred_at,
            ),
            data=ContextsDeletionMarked(context_ids=command.context_ids),
        ),
    )


def _decide_deleted(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _deleted(data)
    mark_contexts_deleted(
        _state(state).contexts, command.context_ids, command.occurred_at
    )
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=CONTEXTS_DELETED,
                source=_deletion_source(),
                at=command.occurred_at,
            ),
            data=ContextsDeleted(
                context_ids=command.context_ids, deleted_at=command.occurred_at
            ),
        ),
    )


def _deleted_tombstones(
    data: BaseModel, state: BaseModel
) -> tuple[MessageTombstone, ...]:
    command = _deleted(data)
    directory = _state(state).contexts
    tombstones: list[MessageTombstone] = []
    for context_id in command.context_ids:
        entry = directory.entry(context_id)
        if entry is None:
            raise LookupError(
                f"Context is absent from the canonical directory: {context_id}"
            )
        tombstones.append(
            MessageTombstone(
                message_id=entry.provisioning_message_id,
                replaced_name=CONTEXT_PROVISIONING,
                name=CONTEXT_TOMBSTONE,
                data=ContextTombstoned(
                    context_id=context_id, deleted_at=command.occurred_at
                ),
            )
        )
    return tuple(tombstones)


def _reduce_deleting(state: BaseModel, message: Message) -> BaseModel:
    current = _state(state)
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextsDeletionMarked,
        location="Context deletion fact",
    )
    directory = mark_contexts_deleting(current.contexts, payload.context_ids)
    return current.model_copy(update={"contexts": directory})


def _reduce_deleted(state: BaseModel, message: Message) -> BaseModel:
    current = _state(state)
    payload = require_closed_frozen_model_instance(
        message.data, model_type=ContextsDeleted, location="Context deleted fact"
    )
    directory = mark_contexts_deleted(
        current.contexts, payload.context_ids, payload.deleted_at
    )
    return current.model_copy(update={"contexts": directory})


def _reduce_tombstone(state: BaseModel, message: Message) -> BaseModel:
    del state
    raise ValueError(
        "A Context tombstone replaces its provisioning Message in place and is "
        f"never appended; message_id={message.meta.id!r}"
    )


def context_provisioning_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=PROVISION_CONTEXT,
            actor_scope=ActorScope.INSTANCE,
            input_model=ProvisionContext,
            fingerprint_projector=FingerprintProjector(
                projection_model=ContextProvisioningIntent,
                covered_input_fields=tuple(ProvisionContext.model_fields),
                project=lambda data: _provision(data).intent,
            ),
            authorizer=_authorize_provision,
            decision=_decide_provision,
            emitted_message_names=(CONTEXT_PROVISIONING,),
        ),
        CommandDefinition(
            name=ACKNOWLEDGE_CONTEXT,
            actor_scope=ActorScope.INSTANCE,
            input_model=AcknowledgeContext,
            fingerprint_projector=FingerprintProjector(
                projection_model=ContextReadyAcknowledged,
                covered_input_fields=tuple(AcknowledgeContext.model_fields),
                project=lambda data: _ack_payload(_acknowledge(data)),
            ),
            authorizer=_authorize_acknowledgement,
            decision=_decide_acknowledgement,
            emitted_message_names=(CONTEXT_READY,),
        ),
        CommandDefinition(
            name=MARK_CONTEXTS_DELETING,
            actor_scope=ActorScope.INSTANCE,
            input_model=MarkContextsDeleting,
            fingerprint_projector=default_fingerprint_projector(MarkContextsDeleting),
            authorizer=_authorize_deleting,
            decision=_decide_deleting,
            emitted_message_names=(CONTEXTS_DELETING,),
        ),
        CommandDefinition(
            name=MARK_CONTEXTS_DELETED,
            actor_scope=ActorScope.INSTANCE,
            input_model=MarkContextsDeleted,
            fingerprint_projector=default_fingerprint_projector(MarkContextsDeleted),
            authorizer=_authorize_deleted,
            decision=_decide_deleted,
            emitted_message_names=(CONTEXTS_DELETED,),
            tombstones=_deleted_tombstones,
        ),
    )


def context_provisioning_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=CONTEXT_PROVISIONING,
            scope=MessageScope.INSTANCE,
            payload=ContextProvisioningIntent,
            schema_version=SchemaVersion(1),
            reducer=_reduce_provision,
        ),
        MessageDefinition(
            name=CONTEXT_READY,
            scope=MessageScope.INSTANCE,
            payload=ContextReadyAcknowledged,
            schema_version=SchemaVersion(1),
            reducer=_reduce_acknowledgement,
        ),
        MessageDefinition(
            name=CONTEXTS_DELETING,
            scope=MessageScope.INSTANCE,
            payload=ContextsDeletionMarked,
            schema_version=SchemaVersion(1),
            reducer=_reduce_deleting,
        ),
        MessageDefinition(
            name=CONTEXTS_DELETED,
            scope=MessageScope.INSTANCE,
            payload=ContextsDeleted,
            schema_version=SchemaVersion(1),
            reducer=_reduce_deleted,
        ),
        MessageDefinition(
            name=CONTEXT_TOMBSTONE,
            scope=MessageScope.INSTANCE,
            payload=ContextTombstoned,
            schema_version=SchemaVersion(1),
            reducer=_reduce_tombstone,
        ),
    )
