from __future__ import annotations

import pytest
from perdura.abi.notice.message import (
    Message,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageScope,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.messaging.definition_registry import (
    DefinitionRegistryError,
    MessageDefinitionRegistry,
)
from perdura.primitive.identities import (
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, ValidationError


class _PayloadV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str


class _PayloadV2(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    priority: int


class _State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int = 0


def _reduce_v1(state: BaseModel, message: Message) -> BaseModel:
    current = _State.model_validate(state)
    _PayloadV1.model_validate(message.data)
    return _State(count=current.count + 1)


def _reduce_v2(state: BaseModel, message: Message) -> BaseModel:
    current = _State.model_validate(state)
    _PayloadV2.model_validate(message.data)
    return _State(count=current.count + 2)


def _v1_definition(name: MessageName | None = None) -> MessageDefinition:
    return MessageDefinition(
        name=name or parse_message_name("plugin.example.notice"),
        scope=MessageScope.CONTEXT,
        payload=_PayloadV1,
        schema_version=SchemaVersion(1),
        reducer=_reduce_v1,
    )


def _v2_definition(name: MessageName | None = None) -> MessageDefinition:
    """A replacement current declaration for the same Message name."""

    return MessageDefinition(
        name=name or parse_message_name("plugin.example.notice"),
        scope=MessageScope.CONTEXT,
        payload=_PayloadV2,
        schema_version=SchemaVersion(2),
        reducer=_reduce_v2,
    )


def _bootstrap(
    definitions: tuple[MessageDefinition, ...],
) -> MessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    for definition in definitions:
        registry.register(definition)
    registry.close()
    return registry


def test_bootstrap_rejects_two_definitions_sharing_one_name() -> None:
    """The registry invariant this change introduces: one object per name."""

    with pytest.raises(DefinitionRegistryError, match="duplicate"):
        _bootstrap((_v1_definition(), _v2_definition()))


@pytest.mark.parametrize(
    ("removed_field", "removed_value"),
    [
        ("current_version", SchemaVersion(1)),
        ("upcasters", ()),
    ],
)
def test_definition_rejects_removed_version_and_upcaster_fields(
    removed_field: str,
    removed_value: object,
) -> None:
    valid_fields = {
        "name": parse_message_name("plugin.example.notice"),
        "scope": MessageScope.CONTEXT,
        "payload": _PayloadV1,
        "schema_version": SchemaVersion(1),
        "reducer": _reduce_v1,
    }

    with pytest.raises(ValidationError, match="extra_forbidden"):
        MessageDefinition.model_validate({**valid_fields, removed_field: removed_value})
