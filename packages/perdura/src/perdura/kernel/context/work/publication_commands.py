"""Record immutable result versions produced by Work completion."""

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import (
    RESULT_VERSION_PUBLISHED,
    PublishedResult,
)
from perdura.kernel.context.work.runtime_message import message
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


def version_facts(versions: tuple[PublishedResult, ...]) -> tuple[Message, ...]:
    return tuple(
        message(
            RESULT_VERSION_PUBLISHED,
            version.ref.version_id,
            version.occurred_at,
            version,
        )
        for version in versions
    )


def _reduce(state: BaseModel, fact: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="result.publication.state"
    )
    version = require_closed_frozen_model_instance(
        fact.data, model_type=PublishedResult, location="result.version.fact"
    )
    context.resources.require(version.file.resource.resource_id)
    if (
        version.ref.context_id != context.record.context_id
        or version.ref.version_id != fact.meta.id
    ):
        raise ValueError("Result version belongs to another owner or fact")
    return context.model_copy(
        update={
            "results": context.results.model_copy(
                update={"versions": (*context.results.versions, version)}
            )
        }
    )


def publication_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=RESULT_VERSION_PUBLISHED,
            scope=MessageScope.CONTEXT,
            payload=PublishedResult,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )
