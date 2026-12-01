"""The one Command that commits a `show(value)` observation fact."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.plugin.observation_shown import OBSERVATION_SHOWN, ObservationShownFact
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

SHOW_OBSERVATION = CommandName("observation.show.publish")

_SOURCE_COMPONENT_ID = RuntimeComponentId("actor:context:observation-shown")


class PublishObservationShown(BaseModel):
    """Commit one Python-value show() observation as a canonical Message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fact: ObservationShownFact
    message_id: MessageId
    occurred_at: OccurredAt


def _authorize_publish_observation_shown(data: BaseModel, state: BaseModel) -> bool:
    del data, state
    return True


def _decide_publish_observation_shown(
    data: BaseModel,
    state: BaseModel,
) -> tuple[Message, ...]:
    del state
    command = require_closed_frozen_model_instance(
        data,
        model_type=PublishObservationShown,
        location="observation_shown_messages.decide_publish_observation_shown.data",
    )
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=OBSERVATION_SHOWN,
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


def observation_shown_message_definition(reducer: MessageReducer) -> MessageDefinition:
    return MessageDefinition(
        name=OBSERVATION_SHOWN,
        scope=MessageScope.CONTEXT,
        payload=ObservationShownFact,
        schema_version=SchemaVersion(1),
        reducer=reducer,
    )


def observation_shown_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=SHOW_OBSERVATION,
            actor_scope=ActorScope.CONTEXT,
            input_model=PublishObservationShown,
            fingerprint_projector=default_fingerprint_projector(
                PublishObservationShown
            ),
            authorizer=_authorize_publish_observation_shown,
            decision=_decide_publish_observation_shown,
            emitted_message_names=(OBSERVATION_SHOWN,),
        ),
    )


__all__ = [
    "SHOW_OBSERVATION",
    "PublishObservationShown",
    "observation_shown_command_definitions",
    "observation_shown_message_definition",
]
