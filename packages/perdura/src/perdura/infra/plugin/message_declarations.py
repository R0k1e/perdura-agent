"""Capture Message declarations in admission and bind inert runtime adapters."""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from dataclasses import dataclass
from types import ModuleType
from typing import Protocol, runtime_checkable

from perdura.abi.json import JsonObject
from perdura.abi.notice.json_migration import (
    JsonFieldPath,
    JsonMigrationChain,
    JsonMigrationStep,
    SequenceWalk,
)
from perdura.abi.notice.message import Message, require_closed_frozen_model_type
from perdura.abi.notice.message_declaration import (
    StoredJsonFieldPath,
    StoredJsonMigrationChain,
    StoredJsonMigrationStep,
    StoredJsonSequenceWalk,
    StoredMessageCondition,
    StoredMessageDefinition,
    StoredMessagePresentation,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessagePresentation,
    MessagePresentationRegistration,
    MessageProjector,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    MessageVisibilityPredicate,
    WakeWhen,
)
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
    package_module_reference,
)
from perdura.abi.plugin.tool_result import PluginToolResultPresentation
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from pydantic import BaseModel, TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


@runtime_checkable
class _JsonMigrationImplementation(Protocol):
    def __call__(self, payload: JsonObject) -> JsonObject: ...


@runtime_checkable
class _JsonLossImplementation(Protocol):
    def __call__(self, payload: JsonObject) -> tuple[str, ...]: ...


def _stored_paths(paths: frozenset[JsonFieldPath]) -> frozenset[StoredJsonFieldPath]:
    return frozenset(
        tuple(
            StoredJsonSequenceWalk(walk=segment)
            if isinstance(segment, SequenceWalk)
            else segment
            for segment in path
        )
        for path in paths
    )


def _runtime_paths(paths: frozenset[StoredJsonFieldPath]) -> frozenset[JsonFieldPath]:
    return frozenset(
        tuple(
            segment.walk if isinstance(segment, StoredJsonSequenceWalk) else segment
            for segment in path
        )
        for path in paths
    )


def _reference(
    value: object, package: PluginModulePackage, module: ModuleType
) -> PluginCallableReference:
    for name, candidate in vars(module).items():
        if name.startswith("__"):
            continue
        found = _attribute_path(candidate, value, name, depth=0)
        if found is not None:
            return package_module_reference(package, module.__name__, found)
    name = getattr(value, "__qualname__", None)
    source = getattr(value, "__module__", None)
    if isinstance(name, str) and isinstance(source, str) and "<locals>" not in name:
        reference = package_module_reference(package, source, name)
        if PLUGIN_MODULE_LOADER.resolve(package, reference) is value:
            return reference
    raise ValueError(
        "Message callable must have a named package-local attribute; " + repr(value)
    )


def _attribute_path(
    candidate: object, target: object, path: str, *, depth: int
) -> str | None:
    if candidate is target:
        return path
    if depth == 5 or not isinstance(candidate, BaseModel):
        return None
    for field in type(candidate).model_fields:
        found = _attribute_path(
            getattr(candidate, field), target, f"{path}.{field}", depth=depth + 1
        )
        if found is not None:
            return found
    return None


def capture_message_declarations(
    package: PluginModulePackage,
    *,
    module: str,
    scope: MessageScope,
) -> tuple[tuple[StoredMessageDefinition, ...], tuple[StoredMessagePresentation, ...]]:
    """Execute package Message authoring only inside admission validation."""

    loaded = PLUGIN_MODULE_LOADER.load_module(package, module)
    # Type-boundary rationale: package authoring is external Python; only
    # validated declaration tuples cross into the stored document below.
    definitions = loaded.message_definitions(scope=scope)
    presentations = loaded.message_presentations()
    if not isinstance(definitions, tuple) or not all(
        isinstance(item, MessageDefinition) for item in definitions
    ):
        raise ValueError(
            "message_definitions must return tuple[MessageDefinition, ...]"
        )
    if not isinstance(presentations, tuple) or not all(
        isinstance(item, MessagePresentationRegistration) for item in presentations
    ):
        raise ValueError(
            "message_presentations must return tuple[MessagePresentationRegistration, ...]"
        )
    stored_definitions = []
    for definition in definitions:
        if inspect.iscoroutinefunction(definition.reducer):
            raise ValueError("Message reducers must be synchronous")
        chain = definition.migration_chain
        stored_chain = (
            None
            if chain is None
            else StoredJsonMigrationChain(
                owner=chain.owner,
                version_field=chain.version_field,
                baseline=chain.baseline,
                current=chain.current,
                steps=tuple(
                    StoredJsonMigrationStep(
                        from_version=step.from_version,
                        to_version=step.to_version,
                        removes=_stored_paths(step.removes),
                        introduces=_stored_paths(step.introduces),
                        migrate=None
                        if step.migrate is None
                        else _reference(step.migrate, package, loaded),
                        describe_loss=None
                        if step.describe_loss is None
                        else _reference(step.describe_loss, package, loaded),
                    )
                    for step in chain.steps
                ),
            )
        )
        stored_definitions.append(
            StoredMessageDefinition(
                name=definition.name,
                scope=definition.scope,
                schema_version=definition.schema_version,
                payload_schema=definition.payload_json_schema(),
                payload=_reference(definition.payload_model(), package, loaded),
                reducer=_reference(definition.reducer, package, loaded),
                migration_chain=stored_chain,
            )
        )
    stored_presentations = []
    for registration in presentations:
        if inspect.iscoroutinefunction(registration.presentation.projector):
            raise ValueError("Message projectors must be synchronous")
        visibility = registration.visibility
        wake_condition = (
            visibility.wake.condition if isinstance(visibility.wake, WakeWhen) else None
        )
        stored_presentations.append(
            StoredMessagePresentation(
                target=registration.target,
                tool_result_plugin=(
                    registration.presentation.projector.name
                    if isinstance(
                        registration.presentation.projector,
                        PluginToolResultPresentation,
                    )
                    else None
                ),
                projector=_reference(
                    registration.presentation.projector, package, loaded
                ),
                visibility=_JSON_OBJECT.validate_python(
                    visibility.model_dump(
                        mode="python", exclude={"admit": True, "wake": {"condition"}}
                    )
                ),
                admit=_stored_condition(visibility.admit, package, loaded),
                wake_condition=_stored_condition(wake_condition, package, loaded),
            )
        )
    return tuple(stored_definitions), tuple(stored_presentations)


def _stored_condition(
    condition: MessageVisibilityCondition | None,
    package: PluginModulePackage,
    module: ModuleType,
) -> StoredMessageCondition | None:
    return (
        None
        if condition is None
        else StoredMessageCondition(
            predicate=_reference(condition.predicate, package, module),
            rule=condition.rule,
        )
    )


@dataclass(frozen=True)
class _Payload:
    package: PluginModulePackage
    declaration: StoredMessageDefinition

    def json_schema(self) -> JsonObject:
        return self.declaration.payload_schema

    def resolve(self) -> type[BaseModel]:
        value = PLUGIN_MODULE_LOADER.resolve(self.package, self.declaration.payload)
        if not isinstance(value, type) or not issubclass(value, BaseModel):
            raise TypeError("Stored Message payload reference must resolve to a model")
        require_closed_frozen_model_type(value, location=str(self.declaration.name))
        return value


@dataclass(frozen=True)
class _Reducer:
    package: PluginModulePackage
    reference: PluginCallableReference

    def __call__(self, state: BaseModel, message: Message) -> BaseModel:
        value = PLUGIN_MODULE_LOADER.resolve(self.package, self.reference)
        if not isinstance(value, MessageReducer) or not callable(value):
            raise TypeError(
                "Stored Message reducer reference must resolve to a callable"
            )
        return value(state, message)


@dataclass(frozen=True)
class _Projector:
    package: PluginModulePackage
    reference: PluginCallableReference

    def __call__(
        self, message: Message, context: AgentViewContext
    ) -> AgentVisibleMessageProjection | None:
        value = PLUGIN_MODULE_LOADER.resolve(self.package, self.reference)
        if not isinstance(value, MessageProjector) or not callable(value):
            raise TypeError(
                "Stored Message projector reference must resolve to a callable"
            )
        return value(message, context)


@dataclass(frozen=True)
class _Predicate:
    package: PluginModulePackage
    reference: PluginCallableReference

    def __call__(self, message: Message, context: MessageVisibilityContext) -> bool:
        value = PLUGIN_MODULE_LOADER.resolve(self.package, self.reference)
        if not isinstance(value, MessageVisibilityPredicate) or not callable(value):
            raise TypeError("Stored visibility predicate must resolve to a callable")
        return value(message, context)


@dataclass(frozen=True)
class _Migration:
    package: PluginModulePackage
    reference: PluginCallableReference

    def __call__(self, payload: JsonObject) -> JsonObject:
        value = PLUGIN_MODULE_LOADER.resolve(self.package, self.reference)
        if not isinstance(value, _JsonMigrationImplementation):
            raise TypeError("Stored migration must resolve to a callable")
        return _JSON_OBJECT.validate_python(value(payload))


@dataclass(frozen=True)
class _LossDescription:
    package: PluginModulePackage
    reference: PluginCallableReference

    def __call__(self, payload: JsonObject) -> tuple[str, ...]:
        value = PLUGIN_MODULE_LOADER.resolve(self.package, self.reference)
        if not isinstance(value, _JsonLossImplementation):
            raise TypeError("Stored loss description must resolve to a callable")
        return TypeAdapter(tuple[str, ...]).validate_python(value(payload))


def bind_message_definition(
    declaration: StoredMessageDefinition,
    *,
    package: PluginModulePackage,
    scope: MessageScope,
) -> MessageDefinition:
    chain = declaration.migration_chain
    migration_chain = (
        None
        if chain is None
        else JsonMigrationChain(
            owner=chain.owner,
            version_field=chain.version_field,
            baseline=chain.baseline,
            current=chain.current,
            steps=tuple(
                JsonMigrationStep(
                    from_version=step.from_version,
                    to_version=step.to_version,
                    removes=_runtime_paths(step.removes),
                    introduces=_runtime_paths(step.introduces),
                    migrate=None
                    if step.migrate is None
                    else _Migration(package, step.migrate),
                    describe_loss=None
                    if step.describe_loss is None
                    else _LossDescription(package, step.describe_loss),
                )
                for step in chain.steps
            ),
        )
    )
    return MessageDefinition(
        name=declaration.name,
        scope=scope,
        schema_version=declaration.schema_version,
        payload=_Payload(package, declaration),
        reducer=_Reducer(package, declaration.reducer),
        migration_chain=migration_chain,
    )


# The audiences a declaration stored before visibility named only whether a
# Message is an input of its Context's Inbox. Each of these made it one.
_INBOX_AUDIENCES = frozenset(
    ("context_broadcast", "delivery_origin_run", "channel_members")
)


def stored_visibility(stored: Mapping[str, object]) -> dict[str, object]:
    """A stored visibility in the current shape.

    A declaration stored earlier names an audience and a lane. The audience
    becomes whether the Message is an Inbox input; the lane is dropped.
    """

    visibility = dict(stored)
    visibility.pop("lane", None)
    audience = visibility.pop("audience", None)
    if "inbox" not in visibility:
        kind = audience.get("kind") if isinstance(audience, dict) else None
        visibility["inbox"] = kind in _INBOX_AUDIENCES
    return visibility


def bind_message_presentation(
    declaration: StoredMessagePresentation, *, package: PluginModulePackage
) -> MessagePresentationRegistration:
    visibility = stored_visibility(declaration.visibility)
    if declaration.admit is not None:
        visibility["admit"] = MessageVisibilityCondition(
            predicate=_Predicate(package, declaration.admit.predicate),
            rule=declaration.admit.rule,
        )
    if declaration.wake_condition is not None:
        wake = declaration.visibility["wake"]
        if not isinstance(wake, dict):
            raise ValueError("Stored wake policy must be an object")
        visibility["wake"] = {
            **wake,
            "condition": MessageVisibilityCondition(
                predicate=_Predicate(package, declaration.wake_condition.predicate),
                rule=declaration.wake_condition.rule,
            ),
        }
    return MessagePresentationRegistration(
        target=declaration.target,
        tool_result_plugin=declaration.tool_result_plugin,
        presentation=MessagePresentation(
            projector=_Projector(package, declaration.projector)
        ),
        visibility=MessageVisibility.model_validate(visibility),
    )
