from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import pytest
from perdura.abi.json import JsonObject
from perdura.abi.notice.json_migration import JsonMigrationChain, JsonMigrationStep
from perdura.abi.notice.message import ExternalProtocolData, Message
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageDefinitionNotFoundError,
    MessageScope,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.messaging.definition_registry import (
    DefinitionRegistryClosedError,
    DefinitionRegistryError,
    MessageDefinitionRegistry,
)
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError


class _V1Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str


class _V2Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    priority: int


class _State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int = 0


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    current = _State.model_validate(state)
    _V2Payload.model_validate(message.data)
    return _State(count=current.count + 1)


def _reduce_v1(state: BaseModel, message: Message) -> BaseModel:
    current = _State.model_validate(state)
    _V1Payload.model_validate(message.data)
    return _State(count=current.count + 1)


def _v1_definition(
    name: MessageName | None = None,
) -> MessageDefinition:
    resolved_name = name or parse_message_name("task.created")
    return MessageDefinition(
        name=resolved_name,
        scope=MessageScope.CONTEXT,
        payload=_V1Payload,
        schema_version=SchemaVersion(1),
        reducer=_reduce_v1,
    )


def _v2_definition(
    name: MessageName | None = None,
) -> MessageDefinition:
    resolved_name = name or parse_message_name("task.created")
    return MessageDefinition(
        name=resolved_name,
        scope=MessageScope.CONTEXT,
        payload=_V2Payload,
        schema_version=SchemaVersion(2),
        reducer=_reduce,
    )


def _migrate_v1_to_v2(payload: JsonObject) -> JsonObject:
    return {**payload, "priority": 0}


def _v1_to_v2_chained_definition(
    name: MessageName | None = None,
) -> MessageDefinition:
    """One definition covering both versions through `migration_chain`.

    The stored `schema_version`
    lives in the log row, not inside the payload's own JSON, so the chain
    disables its own embedded-version check with `version_field=None` and
    `decode_payload` always supplies `from_version` explicitly.
    """

    resolved_name = name or parse_message_name("task.created")
    chain = JsonMigrationChain(
        owner=str(resolved_name),
        version_field=None,
        baseline=SchemaVersion(1),
        current=SchemaVersion(2),
        steps=(
            JsonMigrationStep(
                from_version=SchemaVersion(1),
                to_version=SchemaVersion(2),
                removes=frozenset(),
                introduces=frozenset({("priority",)}),
                migrate=_migrate_v1_to_v2,
            ),
        ),
    )
    return MessageDefinition(
        name=resolved_name,
        scope=MessageScope.CONTEXT,
        payload=_V2Payload,
        schema_version=SchemaVersion(2),
        reducer=_reduce,
        migration_chain=chain,
    )


def test_registry_resolves_every_version_a_migration_chain_covers() -> None:
    definition = _v1_to_v2_chained_definition()
    registry = MessageDefinitionRegistry()
    registry.register(definition)
    registry.close()

    assert registry.resolve(definition.name, SchemaVersion(1)) is definition
    assert registry.resolve(definition.name, SchemaVersion(2)) is definition
    assert registry.resolve_current(definition.name) is definition

    with pytest.raises(MessageDefinitionNotFoundError):
        registry.resolve(parse_message_name("task.created.extra"), SchemaVersion(2))
    with pytest.raises(MessageDefinitionNotFoundError):
        registry.resolve(definition.name, SchemaVersion(3))
    with pytest.raises(MessageDefinitionNotFoundError):
        registry.resolve(definition.name, SchemaVersion(0))

    assert registry.supported_versions(definition.name) == (
        SchemaVersion(1),
        SchemaVersion(2),
    )


def test_registry_reports_a_version_two_only_history() -> None:
    definition = _v2_definition()
    registry = MessageDefinitionRegistry()
    registry.register(definition)
    registry.close()

    assert registry.supported_versions(definition.name) == (SchemaVersion(2),)


def test_registry_closure_rejects_a_duplicate_message_name() -> None:
    registry = MessageDefinitionRegistry()
    registry.register(_v1_definition())
    registry.register(_v2_definition())

    with pytest.raises(
        DefinitionRegistryError,
        match=r"duplicate.*task.created",
    ):
        registry.close()


def test_closed_registry_is_immutable_and_has_no_public_extension_capability() -> None:
    bootstrap = MessageDefinitionRegistry()
    bootstrap.register(_v1_definition())
    bootstrap.close()

    with pytest.raises(DefinitionRegistryClosedError):
        bootstrap.register(_v1_definition(parse_message_name("task.completed")))

    assert not hasattr(bootstrap, "extended")


def test_definition_rejects_mutable_or_open_payload_models() -> None:
    class MutablePayload(BaseModel):
        value: str

    with pytest.raises(ValidationError, match="frozen"):
        MessageDefinition(
            name=parse_message_name("task.created"),
            scope=MessageScope.CONTEXT,
            payload=MutablePayload,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )


def test_definition_recursively_rejects_unsafe_payload_schema_types() -> None:
    class AnyPayload(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: Any

    class ObjectPayload(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: object

    class DictionaryPayload(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: dict[str, int]

    class PathPayload(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: Path

    class ListPayload(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: list[int]

    class SetPayload(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: set[int]

    class MutableNested(BaseModel):
        model_config = ConfigDict(extra="forbid")

        value: str

    class NestedPayload(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        nested: MutableNested

    unsafe_models: tuple[type[BaseModel], ...] = (
        AnyPayload,
        ObjectPayload,
        DictionaryPayload,
        PathPayload,
        ListPayload,
        SetPayload,
        NestedPayload,
    )

    for unsafe_model in unsafe_models:
        with pytest.raises(ValidationError, match="schema closure"):
            MessageDefinition(
                name=parse_message_name("task.unsafe"),
                scope=MessageScope.CONTEXT,
                payload=unsafe_model,
                schema_version=SchemaVersion(1),
                reducer=_reduce,
            )


def test_definition_allows_only_explicit_external_protocol_open_data() -> None:
    class UnmarkedEnvelope(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        content: JsonValue

    class MisappliedMarker(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        content: Annotated[
            str,
            ExternalProtocolData(protocol="example-provider"),
        ]

    class ExternalEnvelope(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        provider: str
        content: Annotated[
            JsonValue,
            ExternalProtocolData(protocol="example-provider"),
        ]

    class OptionalExternalEnvelope(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        content: Annotated[
            JsonValue | None,
            ExternalProtocolData(protocol="example-provider"),
        ] = None

    for rejected_model in (UnmarkedEnvelope, MisappliedMarker):
        with pytest.raises(ValidationError, match="schema closure"):
            MessageDefinition(
                name=parse_message_name("plugin.example.external_received"),
                scope=MessageScope.CONTEXT,
                payload=rejected_model,
                schema_version=SchemaVersion(1),
                reducer=_reduce,
            )

    definition = MessageDefinition(
        name=parse_message_name("plugin.example.external_received"),
        scope=MessageScope.CONTEXT,
        payload=ExternalEnvelope,
        schema_version=SchemaVersion(1),
        reducer=_reduce,
    )

    assert definition.payload is ExternalEnvelope

    optional = MessageDefinition(
        name=parse_message_name("plugin.example.optional_external_received"),
        scope=MessageScope.CONTEXT,
        payload=OptionalExternalEnvelope,
        schema_version=SchemaVersion(1),
        reducer=_reduce,
    )
    assert optional.payload is OptionalExternalEnvelope


def test_registry_decodes_current_payload_and_refuses_another_revision() -> None:
    definition = _v2_definition()
    registry = MessageDefinitionRegistry()
    registry.register(definition)
    registry.close()
    payload = {"title": "current shape", "priority": 5}
    assert registry.decode_payload(
        definition.name, definition.schema_version, payload
    ) == _V2Payload(**payload)
    for other in (definition.schema_version - 1, definition.schema_version + 1):
        with pytest.raises(MessageDefinitionNotFoundError):
            registry.decode_payload(definition.name, SchemaVersion(other), payload)
    with pytest.raises(ValidationError):
        registry.validate_current_payload(definition.name, _V1Payload(title="invalid"))


def test_registry_decodes_pinned_versions_and_validates_the_current_payload() -> None:
    definition = _v1_to_v2_chained_definition()
    registry = MessageDefinitionRegistry()
    registry.register(definition)
    registry.close()

    decoded = registry.decode_payload(
        definition.name,
        SchemaVersion(1),
        {"title": "decode persisted JSON"},
    )
    assert decoded == _V2Payload(title="decode persisted JSON", priority=0)

    current = registry.decode_payload(
        definition.name,
        SchemaVersion(2),
        {"title": "current shape", "priority": 5},
    )
    assert current == _V2Payload(title="current shape", priority=5)

    with pytest.raises(ValidationError):
        registry.decode_payload(
            definition.name,
            SchemaVersion(1),
            {"title": "invalid", "unknown": True},
        )

    with pytest.raises(ValidationError):
        registry.validate_current_payload(
            definition.name,
            _V1Payload(title="old"),
        )
