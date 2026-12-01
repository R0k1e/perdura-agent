"""Structural digest of one durable payload model's persisted shape.

The digest identifies the current shape for its reviewed declaration. It
renders field names, requiredness and annotations while omitting model names,
module paths, docstrings and default values. It uses `model_fields` and the
annotation objects to keep an unchanged model's digest stable across
dependency upgrades.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from enum import Enum
from hashlib import sha256
from types import UnionType
from typing import Annotated, Literal, NamedTuple, NewType, Union, get_args, get_origin

from perdura.abi.json import is_string_object_dict
from perdura.abi.notice.json_migration import JsonFieldPath, SequenceWalk
from pydantic import BaseModel

type StructureShape = dict[str, object]
"""One structure node as JSON data: `{"kind": ..., ...}` per annotation kind."""

_RECURSIVE = "<recursive>"
_SEQUENCE_ORIGINS = (tuple, list, frozenset, set, Sequence)
_MEMORY_ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+")


def structure_digest(annotation: object) -> str:
    """Return the hex sha256 of one persisted payload annotation's structure."""

    return sha256(render_structure(annotation).encode("utf-8")).hexdigest()


def structure_shape(annotation: object) -> StructureShape:
    """Describe one persisted payload annotation's structure as plain JSON data.

    A model names each field, its requiredness and its type. Enums, literals
    and unions name their members.
    """

    return _shape(annotation, ())


def render_structure(annotation: object) -> str:
    """Render one persisted payload annotation's structure as canonical text.

    The annotation is a model type for an ordinary payload and a discriminated
    union for a payload decoded through a `TypeAdapter`; both render through the
    same walk, so a changed discriminator is as visible as a changed field.
    """

    return render_shape(structure_shape(annotation))


def field_paths(annotation: object) -> frozenset[JsonFieldPath]:
    """Every stored field one persisted payload annotation names, as paths.

    The same walk the digest renders, projected differently: a field of a model
    is its own name, a field of a model inside a list is its name behind
    `EACH_ELEMENT`, and a union contributes what each of its members does. The
    walk stops where the stored shape stops being declared -- an opaque JSON
    object has no declared fields, so nothing below it is a path here even
    though a migration may still name one.
    """

    return frozenset(_paths(annotation, (), ()))


def field_paths_digest(paths: frozenset[JsonFieldPath]) -> str:
    """Return the hex sha256 of one path set, rendered in a stable order."""

    rendered = "\n".join(
        sorted(
            "/".join(
                segment if isinstance(segment, str) else segment.value
                for segment in path
            )
            for path in paths
        )
    )
    return sha256(rendered.encode("utf-8")).hexdigest()


def _paths(
    annotation: object,
    prefix: JsonFieldPath,
    stack: tuple[str, ...],
) -> tuple[JsonFieldPath, ...]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        identity = _model_identity(annotation)
        if identity in stack:
            return ()
        nested = (*stack, identity)
        return tuple(
            path
            for name, info in sorted(annotation.model_fields.items())
            for path in (
                (*prefix, name),
                *_paths(info.annotation, (*prefix, name), nested),
            )
        )
    origin = get_origin(annotation)
    if origin is None:
        return ()
    arguments = get_args(annotation)
    if origin is Annotated:
        head, *_metadata = arguments
        return _paths(head, prefix, stack)
    if origin is Union or origin is UnionType:
        return tuple(
            path for argument in arguments for path in _paths(argument, prefix, stack)
        )
    if origin in _SEQUENCE_ORIGINS:
        return tuple(
            path
            for argument in arguments
            if argument is not Ellipsis
            for path in _paths(argument, (*prefix, SequenceWalk.EACH_ELEMENT), stack)
        )
    return ()


def _model_identity(model_type: type[BaseModel]) -> str:
    return f"{model_type.__module__}.{model_type.__qualname__}"


def _model_shape(model_type: type[BaseModel], stack: tuple[str, ...]) -> StructureShape:
    identity = _model_identity(model_type)
    if identity in stack:
        return {"kind": "recursive"}
    nested = (*stack, identity)
    return {
        "kind": "model",
        "fields": {
            name: {
                "required": info.is_required(),
                "type": _shape(info.annotation, nested),
                "constraints": sorted(_stable_repr(item) for item in info.metadata),
            }
            for name, info in sorted(model_type.model_fields.items())
        },
    }


def _stable_repr(value: object) -> str:
    """Render one opaque object without the per-process identity in its repr.

    Validator metadata carries function objects whose default repr embeds a
    memory address, which would make the digest differ between runs of the same
    unchanged model. Dropping the address keeps the function's identity while
    making the rendering reproducible.
    """

    return _MEMORY_ADDRESS.sub("", repr(value))


def _shape(annotation: object, stack: tuple[str, ...]) -> StructureShape:
    if annotation is None or annotation is type(None):
        return {"kind": "none"}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _model_shape(annotation, stack)
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return {
            "kind": "enum",
            "members": sorted(_render_constant(member) for member in annotation),
        }
    if isinstance(annotation, NewType):
        return {
            "kind": "newtype",
            "name": annotation.__name__,
            "supertype": _shape(annotation.__supertype__, stack),
        }
    origin = get_origin(annotation)
    if origin is not None:
        return _generic_shape(origin, get_args(annotation), stack)
    if isinstance(annotation, type):
        return {"kind": "type", "name": annotation.__name__}
    return {"kind": "opaque", "repr": _stable_repr(annotation)}


def _generic_shape(
    origin: object,
    arguments: Sequence[object],
    stack: tuple[str, ...],
) -> StructureShape:
    if origin is Literal:
        return {
            "kind": "literal",
            "values": sorted(_render_constant(value) for value in arguments),
        }
    if origin is Annotated:
        head, *metadata = arguments
        return {
            "kind": "annotated",
            "head": _shape(head, stack),
            "constraints": sorted(_stable_repr(item) for item in metadata),
        }
    if origin is Union or origin is UnionType:
        return {
            "kind": "union",
            "members": sorted(
                (_shape(argument, stack) for argument in arguments),
                key=render_shape,
            ),
        }
    return {
        "kind": "generic",
        "origin": _render_origin(origin),
        "args": [_shape(argument, stack) for argument in arguments],
    }


def _render_origin(origin: object) -> str:
    if isinstance(origin, type):
        return origin.__name__
    return _stable_repr(origin)


def _render_constant(value: object) -> str:
    if isinstance(value, Enum):
        return f"member({value.value!r})"
    if value is Ellipsis:
        return "ellipsis"
    return _stable_repr(value)


class ShapeField(NamedTuple):
    """One model field of a structure shape."""

    required: bool
    type: StructureShape
    constraints: list[str]


def shape_text(shape: StructureShape, key: str) -> str:
    value = shape[key]
    if not isinstance(value, str):
        raise ValueError(f"structure shape: expected text; key={key!r}")
    return value


def shape_texts(shape: StructureShape, key: str) -> list[str]:
    value = shape[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"structure shape: expected a list of text; key={key!r}")
    return [item for item in value if isinstance(item, str)]


def _node(value: object) -> StructureShape:
    if not is_string_object_dict(value):
        raise ValueError("structure shape: expected a node object")
    return value


def shape_child(shape: StructureShape, key: str) -> StructureShape:
    return _node(shape[key])


def shape_children(shape: StructureShape, key: str) -> list[StructureShape]:
    value = shape[key]
    if not isinstance(value, list):
        raise ValueError(f"structure shape: expected a list of nodes; key={key!r}")
    return [_node(item) for item in value]


def shape_fields(shape: StructureShape) -> dict[str, ShapeField]:
    value = shape["fields"]
    if not is_string_object_dict(value):
        raise ValueError("structure shape: expected a field table")
    fields: dict[str, ShapeField] = {}
    for name, raw in value.items():
        field = _node(raw)
        required = field["required"]
        if not isinstance(required, bool):
            raise ValueError(
                f"structure shape: required must be a bool; field={name!r}"
            )
        fields[name] = ShapeField(
            required=required,
            type=shape_child(field, "type"),
            constraints=shape_texts(field, "constraints"),
        )
    return fields


def render_shape(shape: StructureShape) -> str:
    """Render a structure shape as the canonical text the digest hashes."""

    kind = shape_text(shape, "kind")
    if kind == "none":
        return "none"
    if kind == "recursive":
        return _RECURSIVE
    if kind == "model":
        rendered = ",".join(
            f"{name}:{'required' if field.required else 'optional'}"
            f"={render_shape(field.type)}{_render_constraints(field.constraints)}"
            for name, field in sorted(shape_fields(shape).items())
        )
        return f"model({rendered})"
    if kind == "enum":
        return f"enum({','.join(shape_texts(shape, 'members'))})"
    if kind == "newtype":
        supertype = render_shape(shape_child(shape, "supertype"))
        return f"newtype({shape_text(shape, 'name')},{supertype})"
    if kind == "literal":
        return f"literal({','.join(shape_texts(shape, 'values'))})"
    if kind == "annotated":
        head = render_shape(shape_child(shape, "head"))
        return f"annotated({head},[{','.join(shape_texts(shape, 'constraints'))}])"
    if kind == "union":
        members = ",".join(
            render_shape(member) for member in shape_children(shape, "members")
        )
        return f"union({members})"
    if kind == "generic":
        arguments = ",".join(
            render_shape(argument) for argument in shape_children(shape, "args")
        )
        return f"{shape_text(shape, 'origin')}[{arguments}]"
    if kind == "type":
        return f"type({shape_text(shape, 'name')})"
    return f"opaque({shape_text(shape, 'repr')})"


def _render_constraints(constraints: Sequence[str]) -> str:
    """Render constraints Pydantic lifted out of a field's own annotation."""

    return f"[{','.join(constraints)}]" if constraints else ""


__all__ = [
    "ShapeField",
    "StructureShape",
    "field_paths",
    "field_paths_digest",
    "render_shape",
    "render_structure",
    "shape_child",
    "shape_children",
    "shape_fields",
    "shape_text",
    "shape_texts",
    "structure_digest",
    "structure_shape",
]
