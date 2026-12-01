"""Serializable package-owned Message declarations."""

from perdura.abi.json import JsonObject
from perdura.abi.notice.json_migration import SequenceWalk
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.primitive.identities import PluginName, SchemaVersion
from pydantic import BaseModel, ConfigDict


class StoredJsonSequenceWalk(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    walk: SequenceWalk


type StoredJsonFieldPath = tuple[str | StoredJsonSequenceWalk, ...]


class StoredJsonMigrationStep(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    from_version: SchemaVersion
    to_version: SchemaVersion
    removes: frozenset[StoredJsonFieldPath]
    introduces: frozenset[StoredJsonFieldPath]
    migrate: PluginCallableReference | None = None
    describe_loss: PluginCallableReference | None = None


class StoredJsonMigrationChain(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: str
    version_field: str | None
    baseline: SchemaVersion
    current: SchemaVersion
    steps: tuple[StoredJsonMigrationStep, ...]


class StoredMessageDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: MessageName
    scope: MessageScope
    schema_version: SchemaVersion
    payload_schema: JsonObject
    payload: PluginCallableReference
    reducer: PluginCallableReference
    migration_chain: StoredJsonMigrationChain | None = None


class StoredMessageCondition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    predicate: PluginCallableReference
    rule: str


class StoredMessagePresentation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    target: MessageName
    tool_result_plugin: PluginName | None
    projector: PluginCallableReference
    visibility: JsonObject
    admit: StoredMessageCondition | None = None
    wake_condition: StoredMessageCondition | None = None


__all__ = [
    "StoredJsonFieldPath",
    "StoredJsonMigrationChain",
    "StoredJsonMigrationStep",
    "StoredJsonSequenceWalk",
    "StoredMessageCondition",
    "StoredMessageDefinition",
    "StoredMessagePresentation",
]
