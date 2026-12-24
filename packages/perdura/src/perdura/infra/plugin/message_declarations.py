"""Capture the Message declarations of a package during its admission."""

from __future__ import annotations

import inspect
from types import ModuleType

from perdura.abi.json import JsonObject
from perdura.abi.notice.json_migration import (
    JsonFieldPath,
    SequenceWalk,
)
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
    MessageScope,
)
from perdura.abi.notice.message_transform import (
    MessagePresentationRegistration,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibilityCondition,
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


__all__ = ["capture_message_declarations"]
