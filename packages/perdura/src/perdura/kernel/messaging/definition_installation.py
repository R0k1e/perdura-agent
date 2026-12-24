"""The Message definitions one Actor and its log work with."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_visibility import MessageVisibility
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


class EffectiveMessageDefinitionRegistry:
    """Read-only resolver over one closed Message definition registry."""

    def __init__(
        self,
        bootstrap: MessageDefinitionRegistry,
    ) -> None:
        bootstrap._require_closed()
        self._snapshot = bootstrap

    @property
    def is_closed(self) -> bool:
        return True

    def snapshot(self) -> MessageDefinitionRegistry:
        """The closed registry itself."""

        return self._snapshot

    def resolve(
        self,
        name: MessageName,
        schema_version: SchemaVersion,
    ) -> MessageDefinition:
        return self.snapshot().resolve(name, schema_version)

    def resolve_current(self, name: MessageName) -> MessageDefinition:
        return self.snapshot().resolve_current(name)

    def supported_versions(self, name: MessageName) -> tuple[SchemaVersion, ...]:
        return self.snapshot().supported_versions(name)

    def resolve_visibility(self, name: MessageName) -> MessageVisibility:
        """The registration's declared visibility."""

        return self.snapshot().resolve_visibility(name)

    def has_visibility(self, name: MessageName) -> bool:
        return self.snapshot().has_visibility(name)

    def validate_current_payload(
        self,
        name: MessageName,
        payload: BaseModel,
    ) -> BaseModel:
        return self.snapshot().validate_current_payload(name, payload)

    def decode_payload(
        self,
        name: MessageName,
        schema_version: SchemaVersion,
        raw_payload: object,
    ) -> BaseModel:
        return self.snapshot().decode_payload(
            name,
            schema_version,
            raw_payload,
        )


__all__ = ["EffectiveMessageDefinitionRegistry"]
