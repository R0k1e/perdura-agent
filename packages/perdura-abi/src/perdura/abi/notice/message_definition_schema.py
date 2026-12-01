"""Pure-data projection of one Message definition's payload shape.

`MessageDefinition.payload` is a closed frozen model, so its JSON schema is
derivable without any authoring burden. This module turns that schema into
values that cross a contract boundary: no type object, no callable.

Nesting is flattened rather than inlined. A field whose type is another model
carries that model's name, and the model's own fields appear exactly once in
`nested_models`. A consumer therefore renders one level and opens the rest on
demand, without the response repeating a model at every place it is referenced.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.notice.message_declaration import StoredMessageDefinition
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.primitive.identities import SchemaVersion
from perdura.primitive.json import JsonObject, JsonValue
from pydantic import BaseModel, ConfigDict

_DEFINITIONS_KEY = "$defs"
_REFERENCE_KEY = "$ref"
_REFERENCE_PREFIX = f"#/{_DEFINITIONS_KEY}/"
_ANY_TYPE = "any"


class MessagePayloadField(BaseModel):
    """One declared field of a Message payload model."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    type: str
    required: bool
    description: str = ""


class MessagePayloadModel(BaseModel):
    """One type referenced by a payload, addressed by the name a field carries.

    A model declares `fields` and no `values`; an enum declares `values` and no
    `fields`. Both reach a reader the same way, because a field naming a type
    nothing can look up discloses nothing at all.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    fields: tuple[MessagePayloadField, ...] = ()
    values: tuple[JsonValue, ...] = ()


class MessageDefinitionSchema(BaseModel):
    """What one exact Message carries, as declared by its payload model."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: MessageName
    schema_version: SchemaVersion
    scope: MessageScope
    top_level_fields: tuple[MessagePayloadField, ...] = ()
    nested_models: tuple[MessagePayloadModel, ...] = ()


def message_definition_schema(
    definition: MessageDefinition,
) -> MessageDefinitionSchema:
    """Project one definition's payload shape as values."""

    return _definition_schema(
        name=definition.name,
        schema_version=definition.schema_version,
        scope=definition.scope,
        document=definition.payload_json_schema(),
    )


def stored_message_definition_schema(
    definition: StoredMessageDefinition,
) -> MessageDefinitionSchema:
    """Project an admitted payload shape without resolving its Python model."""
    return _definition_schema(
        name=definition.name,
        schema_version=definition.schema_version,
        scope=definition.scope,
        document=definition.payload_schema,
    )


def _definition_schema(
    *,
    name: MessageName,
    schema_version: SchemaVersion,
    scope: MessageScope,
    document: JsonObject,
) -> MessageDefinitionSchema:
    nested_by_name = _object_schemas(_mapping(document.get(_DEFINITIONS_KEY)))
    top_level_fields = _fields(document)
    referenced = _referenced_model_names(top_level_fields, nested_by_name)
    return MessageDefinitionSchema(
        name=name,
        schema_version=schema_version,
        scope=scope,
        top_level_fields=top_level_fields,
        nested_models=tuple(
            MessagePayloadModel(
                name=name,
                fields=_fields(nested_by_name[name]),
                values=_enum_values(nested_by_name[name]),
            )
            for name in referenced
        ),
    )


def _referenced_model_names(
    top_level_fields: tuple[MessagePayloadField, ...],
    nested_by_name: Mapping[str, Mapping[str, JsonValue]],
) -> tuple[str, ...]:
    """Close the reference graph over the models the payload can actually reach.

    A model reachable only through another model still needs its own entry, and
    a `$defs` entry nothing references is not part of this payload's shape.
    """

    ordered: list[str] = []
    pending = [
        name
        for field in top_level_fields
        for name in _model_names_in(field.type)
        if name in nested_by_name
    ]
    while pending:
        name = pending.pop(0)
        if name in ordered:
            continue
        ordered.append(name)
        pending.extend(
            reference
            for field in _fields(nested_by_name[name])
            for reference in _model_names_in(field.type)
            if reference in nested_by_name
        )
    return tuple(ordered)


def _model_names_in(type_label: str) -> tuple[str, ...]:
    """Read back the model names a rendered type label mentions."""

    flattened = type_label.replace("array[", " ").replace("]", " ")
    candidates = (candidate.strip() for candidate in flattened.split("|"))
    return tuple(candidate for candidate in candidates if candidate)


def _object_schemas(
    definitions: Mapping[str, JsonValue],
) -> dict[str, Mapping[str, JsonValue]]:
    """Keep the `$defs` entries a field can name: models and enums alike.

    A model declares `properties`, an enum declares `enum`. Anything declaring
    neither is a `$defs` entry no rendered type label can resolve to.
    """

    schemas: dict[str, Mapping[str, JsonValue]] = {}
    for name, node in definitions.items():
        entry = _mapping(node)
        if entry.get("properties") is not None or entry.get("enum") is not None:
            schemas[name] = entry
    return schemas


def _enum_values(schema: Mapping[str, JsonValue]) -> tuple[JsonValue, ...]:
    members = schema.get("enum")
    if members is None:
        return ()
    return tuple(_values(members))


def _fields(schema: Mapping[str, JsonValue]) -> tuple[MessagePayloadField, ...]:
    properties = _mapping(schema.get("properties"))
    required = frozenset(_strings(schema.get("required")))
    return tuple(
        _field(name, _mapping(node), required=name in required)
        for name, node in properties.items()
    )


def _field(
    name: str,
    node: Mapping[str, JsonValue],
    *,
    required: bool,
) -> MessagePayloadField:
    description = node.get("description")
    return MessagePayloadField(
        name=name,
        type=_type_label(node),
        required=required,
        description=description if isinstance(description, str) else "",
    )


def _type_label(node: Mapping[str, JsonValue]) -> str:
    """Render one JSON schema node as the shape its author declared."""

    reference = node.get(_REFERENCE_KEY)
    if isinstance(reference, str):
        return _reference_name(reference)
    alternatives = node.get("anyOf")
    if alternatives is not None:
        return " | ".join(
            _type_label(_mapping(alternative)) for alternative in _values(alternatives)
        )
    declared = node.get("type")
    if declared == "array":
        items = node.get("items")
        if items is None:
            return "array"
        return f"array[{_type_label(_mapping(items))}]"
    if isinstance(declared, str):
        return declared
    return _ANY_TYPE


def _reference_name(reference: str) -> str:
    if not reference.startswith(_REFERENCE_PREFIX):
        raise ValueError(
            "message_definition_schema._reference_name: expected a local model "
            f"reference; expected_prefix={_REFERENCE_PREFIX!r} actual={reference!r}"
        )
    return reference[len(_REFERENCE_PREFIX) :]


def _mapping(value: JsonValue | None) -> dict[str, JsonValue]:
    """Read one absent-or-object schema slot.

    Absence is ordinary: a payload with no nested model carries no `$defs`, and
    a scalar node carries no `properties`. A slot that is present but is not an
    object is a producer defect, not an empty one.
    """

    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    raise ValueError(
        "message_definition_schema._mapping: expected a JSON object; "
        f"actual_type={type(value).__name__!r} value={value!r}"
    )


def _values(value: JsonValue | None) -> list[JsonValue]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    raise ValueError(
        "message_definition_schema._values: expected a JSON array; "
        f"actual_type={type(value).__name__!r} value={value!r}"
    )


def _strings(value: JsonValue | None) -> tuple[str, ...]:
    return tuple(item for item in _values(value) if isinstance(item, str))


__all__ = [
    "MessageDefinitionSchema",
    "MessagePayloadField",
    "MessagePayloadModel",
    "message_definition_schema",
    "stored_message_definition_schema",
]
