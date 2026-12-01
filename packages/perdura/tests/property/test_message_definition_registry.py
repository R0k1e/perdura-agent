from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageDefinitionNotFoundError,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.messaging.definition_registry import (
    DefinitionRegistryError,
    MessageDefinitionRegistry,
)
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel, ConfigDict


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


class _State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    current = _State.model_validate(state)
    payload = _Payload.model_validate(message.data)
    return _State(value=current.value + payload.value)


def _definition(name: str, version: int = 1) -> MessageDefinition:
    return MessageDefinition(
        name=parse_message_name(name),
        scope=MessageScope.CONTEXT,
        payload=_Payload,
        schema_version=SchemaVersion(version),
        reducer=_reduce,
    )


_SEGMENT = st.text(
    alphabet=st.characters(whitelist_categories=("Ll",)),
    min_size=1,
    max_size=8,
)
_NAME = st.tuples(_SEGMENT, _SEGMENT).map(lambda parts: ".".join(parts))


@given(st.lists(_NAME, min_size=1, max_size=20, unique=True))
def test_exact_registry_resolution_is_independent_of_registration_order(
    names: list[str],
) -> None:
    forward = MessageDefinitionRegistry()
    reverse = MessageDefinitionRegistry()
    for name in names:
        forward.register(_definition(name))
    for name in reversed(names):
        reverse.register(_definition(name))
    forward.close()
    reverse.close()

    for name in names:
        message_name = parse_message_name(name)
        assert forward.resolve(message_name, SchemaVersion(1)).name == message_name
        assert reverse.resolve(message_name, SchemaVersion(1)).name == message_name


@given(_NAME, _SEGMENT)
def test_registry_never_uses_prefix_or_family_fallback(name: str, suffix: str) -> None:
    registry = MessageDefinitionRegistry()
    registry.register(_definition(name))
    registry.close()

    with pytest.raises(MessageDefinitionNotFoundError):
        registry.resolve(parse_message_name(f"{name}.{suffix}"), SchemaVersion(1))


@given(_NAME)
def test_registry_rejects_duplicate_exact_authority(name: str) -> None:
    registry = MessageDefinitionRegistry()
    registry.register(_definition(name))
    registry.register(_definition(name))

    with pytest.raises(DefinitionRegistryError, match="duplicate"):
        registry.close()
