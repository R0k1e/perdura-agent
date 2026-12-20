"""Plugin-author contract for canonical message declarations."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Protocol, Self, runtime_checkable

from perdura.abi.json import JsonObject
from perdura.abi.notice.json_migration import JsonMigrationChain
from perdura.abi.notice.message import Message, require_closed_frozen_model_type
from perdura.abi.notice.message_name import MessageName
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel, ConfigDict, TypeAdapter, model_validator

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


class MessageDefinitionNotFoundError(LookupError):
    """No exact definition supports the requested name and version."""


@unique
class MessageScope(StrEnum):
    INSTANCE = "instance"
    CONTEXT = "context"


@runtime_checkable
class MessageReducer(Protocol):
    def __call__(self, state: BaseModel, message: Message) -> BaseModel: ...


@runtime_checkable
class DeferredMessagePayload(Protocol):
    """Stored shape with a model acquired only for payload execution."""

    def json_schema(self) -> JsonObject: ...

    def resolve(self) -> type[BaseModel]: ...


class MessageDefinition(BaseModel):
    """One current declaration for a canonical Message name.

    A registry holds exactly one of these per `MessageName` (never one per
    `(name, schema_version)`); `migration_chain` is what lets a single
    definition still read bytes an earlier build wrote at an older version.
    `migration_chain` is `None` for the ordinary case, where `schema_version`
    is the only version any build has ever written and `decode_payload`
    validates raw bytes against `payload` directly.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    name: MessageName
    scope: MessageScope
    payload: type[BaseModel] | DeferredMessagePayload
    schema_version: SchemaVersion
    reducer: MessageReducer
    migration_chain: JsonMigrationChain | None = None

    @model_validator(mode="after")
    def _validate_definition(self) -> Self:
        if isinstance(self.payload, type):
            if not issubclass(self.payload, BaseModel):
                raise ValueError("MessageDefinition.payload must be a model type")
            require_closed_frozen_model_type(
                self.payload,
                location=f"MessageDefinition[{self.name}].payload",
            )
        if (
            self.migration_chain is not None
            and self.migration_chain.current != self.schema_version
        ):
            raise ValueError(
                f"MessageDefinition[{self.name}]: migration_chain.current must "
                "equal schema_version; "
                f"migration_chain.current={self.migration_chain.current!r} "
                f"schema_version={self.schema_version!r}"
            )
        return self

    def payload_model(self) -> type[BaseModel]:
        """Resolve the exact payload model at its validation boundary."""

        if isinstance(self.payload, type):
            if not issubclass(self.payload, BaseModel):
                raise ValueError("MessageDefinition.payload must be a model type")
            return self.payload
        return self.payload.resolve()

    def payload_json_schema(self) -> JsonObject:
        if isinstance(self.payload, type):
            if not issubclass(self.payload, BaseModel):
                raise ValueError("MessageDefinition.payload must be a model type")
            return _JSON_OBJECT_ADAPTER.validate_python(
                self.payload.model_json_schema()
            )
        return self.payload.json_schema()

    def payload_field_names(self) -> frozenset[str]:
        if isinstance(self.payload, type):
            if not issubclass(self.payload, BaseModel):
                raise ValueError("MessageDefinition.payload must be a model type")
            return frozenset(self.payload.model_fields)
        properties = self.payload.json_schema().get("properties", {})
        if not isinstance(properties, dict):
            raise ValueError(
                "Stored Message payload schema must have object properties"
            )
        return frozenset(properties)

    def current_json(
        self,
        raw_payload: object,
        *,
        from_version: SchemaVersion,
    ) -> object:
        """Return one stored JSON payload in the current stored shape."""

        if from_version == self.schema_version:
            return raw_payload
        if self.migration_chain is None:
            raise ValueError(
                f"MessageDefinition[{self.name}].current_json: no migration_chain "
                "to bridge a version other than the current one; "
                f"from_version={from_version!r} schema_version={self.schema_version!r}"
            )
        return self.migration_chain.migrate_from(
            _JSON_OBJECT_ADAPTER.validate_python(raw_payload),
            from_version=from_version,
        ).payload

    def decode_payload(
        self,
        raw_payload: object,
        *,
        from_version: SchemaVersion,
    ) -> BaseModel:
        return self.payload_model().model_validate(
            self.current_json(raw_payload, from_version=from_version)
        )


__all__ = [
    "DeferredMessagePayload",
    "MessageDefinition",
    "MessageDefinitionNotFoundError",
    "MessageReducer",
    "MessageScope",
]
