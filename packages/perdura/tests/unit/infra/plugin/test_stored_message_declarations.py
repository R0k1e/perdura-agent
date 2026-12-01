"""Stored Message metadata stays inert until a runtime operation needs code."""

from hashlib import sha256
from pathlib import Path

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_definition_schema import message_definition_schema
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.infra.plugin.message_definition_package import (
    capture_message_declarations,
    materialize_message_declarations,
)
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel


def test_stored_metadata_closes_and_projects_without_loading_plugin_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "weather"
    root.mkdir()
    source = """from pydantic import BaseModel, ConfigDict
from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MessagePresentation, MessagePresentationRegistration
from perdura.abi.notice.message_visibility import OwnRunAudience, MessageVisibility, WakeAlways
from perdura.primitive.identities import SchemaVersion
class Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    city: str
def reduce_weather(state, message):
    return state
def message_definitions(*, scope):
    return (MessageDefinition(name=parse_message_name("plugin.weather.ready"), scope=scope, payload=Payload, schema_version=SchemaVersion(1), reducer=reduce_weather),)
def project(message, context):
    return None
def message_presentations():
    return (MessagePresentationRegistration(target=parse_message_name("plugin.weather.ready"), presentation=MessagePresentation(projector=project), visibility=MessageVisibility(audience=OwnRunAudience(field="city"), wake=WakeAlways())),)
"""
    (root / "plugin.py").write_text(source)
    package = PluginModulePackage(
        name=PluginName("weather"),
        content_digest=PluginContentDigest(sha256(source.encode()).hexdigest()),
        root=root,
    )
    definitions, presentations = capture_message_declarations(
        package,
        module="plugin",
        scope=MessageScope.CONTEXT,
    )
    restored = type(definitions[0]).model_validate_json(
        definitions[0].model_dump_json()
    )
    requested: list[tuple[object, ...]] = []

    def refuse_resolution(*args: object, **kwargs: object) -> object:
        requested.append(args)
        raise RuntimeError("metadata must not load executable code")

    monkeypatch.setattr(PLUGIN_MODULE_LOADER, "resolve", refuse_resolution)
    artifacts = materialize_message_declarations(
        (restored,),
        presentations,
        package=package,
        scope=MessageScope.INSTANCE,
    )
    registry = MessageDefinitionRegistry()
    registry.register(artifacts.definitions[0])
    for registration in artifacts.presentations:
        registry.register_presentation(
            registration.target,
            registration.presentation,
            owner="weather",
            visibility=registration.visibility,
        )
    registry.close()
    definition = registry.resolve_current(restored.name)
    shape = message_definition_schema(definition)
    assert shape.scope is MessageScope.INSTANCE
    assert [(field.name, field.type) for field in shape.top_level_fields] == [
        ("city", "string")
    ]
    assert registry.supported_versions(restored.name) == (SchemaVersion(1),)
    assert requested == []


def test_stored_migration_and_runtime_behaviors_resolve_through_package_loader(
    tmp_path: Path,
) -> None:
    source = """from pydantic import BaseModel, ConfigDict
from perdura.abi.notice.json_migration import JsonMigrationChain, JsonMigrationStep
from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MessagePresentation, MessagePresentationRegistration, AgentVisibleMessageProjection
from perdura.abi.notice.message_visibility import ContextBroadcastAudience, MessageVisibility, WakeAlways
from perdura.primitive.identities import SchemaVersion
class Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    city: str
    summary: str
class State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    last_city: str = ""
def migrate(payload):
    return {"city": payload["city"], "summary": "Migrated"}
def losses(payload):
    return ("old forecast dropped",)
def reduce_weather(state, message):
    return State(last_city=message.data.city)
class Projector:
    def __call__(self, message, context):
        return AgentVisibleMessageProjection(data={"forecast": message.data.summary})
PROJECTOR = Projector()
CHAIN = JsonMigrationChain(owner="weather", version_field=None, baseline=SchemaVersion(1), current=SchemaVersion(2), steps=(JsonMigrationStep(from_version=SchemaVersion(1), to_version=SchemaVersion(2), removes=frozenset({("old",)}), introduces=frozenset({("summary",)}), migrate=migrate, describe_loss=losses),))
def message_definitions(*, scope):
    return (MessageDefinition(name=parse_message_name("plugin.weather.ready"), scope=scope, payload=Payload, schema_version=SchemaVersion(2), reducer=reduce_weather, migration_chain=CHAIN),)
def message_presentations():
    return (MessagePresentationRegistration(target=parse_message_name("plugin.weather.ready"), presentation=MessagePresentation(projector=PROJECTOR), visibility=MessageVisibility(audience=ContextBroadcastAudience(), wake=WakeAlways())),)
"""
    (tmp_path / "plugin.py").write_text(source)
    package = PluginModulePackage(
        name=PluginName("weather"),
        content_digest=PluginContentDigest(sha256(source.encode()).hexdigest()),
        root=tmp_path,
    )
    definitions, presentations = capture_message_declarations(
        package, module="plugin", scope=MessageScope.CONTEXT
    )
    stored_definition = type(definitions[0]).model_validate_json(
        definitions[0].model_dump_json()
    )
    stored_presentation = type(presentations[0]).model_validate_json(
        presentations[0].model_dump_json()
    )
    artifacts = materialize_message_declarations(
        (stored_definition,),
        (stored_presentation,),
        package=package,
        scope=MessageScope.CONTEXT,
    )
    definition = artifacts.definitions[0]
    data = definition.decode_payload(
        {"city": "Oslo", "old": "old forecast"}, from_version=SchemaVersion(1)
    )
    message = Message(
        meta=MessageMeta(
            id=MessageId("forecast"),
            name=definition.name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("weather"),
            ),
            at=OccurredAt(1),
        ),
        data=data,
    )
    state_type = PLUGIN_MODULE_LOADER.resolve(package, "plugin:State")
    assert isinstance(state_type, type) and issubclass(state_type, BaseModel)
    state = state_type()
    reduced = definition.reducer(state, message)
    visible = artifacts.presentations[0].presentation.projector(
        message, AgentViewContext()
    )
    assert reduced.model_dump() == {"last_city": "Oslo"}
    assert visible is not None
    assert visible.data == {"forecast": "Migrated"}
    assert definition.migration_chain is not None
    assert definition.migration_chain.migrate_from(
        {"city": "Oslo", "old": "old forecast"}, from_version=SchemaVersion(1)
    ).losses == ("old forecast dropped",)


def test_stored_migration_preserves_sequence_walk_and_literal_field_names(
    tmp_path: Path,
) -> None:
    source = """from pydantic import BaseModel, ConfigDict
from perdura.abi.notice.json_migration import JsonMigrationChain, JsonMigrationStep, SequenceWalk
from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import SchemaVersion
class Entry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    city: str
class Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    entries: tuple[Entry, ...]
def reduce_weather(state, message):
    return state
CHAIN = JsonMigrationChain(owner="weather", version_field=None, baseline=SchemaVersion(1), current=SchemaVersion(2), steps=(JsonMigrationStep(from_version=SchemaVersion(1), to_version=SchemaVersion(2), removes=frozenset({("entries", SequenceWalk.EACH_ELEMENT, "old"), ("each_element",)}), introduces=frozenset()),))
def message_definitions(*, scope):
    return (MessageDefinition(name=parse_message_name("plugin.weather.ready"), scope=scope, payload=Payload, schema_version=SchemaVersion(2), reducer=reduce_weather, migration_chain=CHAIN),)
def message_presentations():
    return ()
"""
    (tmp_path / "plugin.py").write_text(source)
    package = PluginModulePackage(
        name=PluginName("weather"),
        content_digest=PluginContentDigest(sha256(source.encode()).hexdigest()),
        root=tmp_path,
    )
    definitions, presentations = capture_message_declarations(
        package, module="plugin", scope=MessageScope.CONTEXT
    )
    restored = type(definitions[0]).model_validate_json(
        definitions[0].model_dump_json()
    )
    artifacts = materialize_message_declarations(
        (restored,), presentations, package=package, scope=MessageScope.CONTEXT
    )
    decoded = artifacts.definitions[0].decode_payload(
        {"entries": [{"city": "Oslo", "old": "snow"}], "each_element": "literal field"},
        from_version=SchemaVersion(1),
    )
    assert decoded.model_dump(mode="json") == {"entries": [{"city": "Oslo"}]}
