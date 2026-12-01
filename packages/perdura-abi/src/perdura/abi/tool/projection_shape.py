"""The one state Shape a Handle's declared state projection defines.

A Handle's ``HandleProjectionSpec`` is the one author of which state fields it
shows and how they are keyed. The ``[Handles]`` row, ``state()`` and
the after-state a mutating method returns are that projection, so the Shape
that names them is derived from the same spec and cannot drift from it.
"""

from __future__ import annotations

from perdura.abi.tool.shape_documentation import ShapeDoc, ShapeFieldDoc
from perdura.abi.tool.specification import (
    HandleBoolProjection,
    HandleFlagSummaryProjection,
    HandleScalarProjection,
    HandleSpec,
    HandleVectorSummaryProjection,
)

_STATE_SUFFIX = "StateDict"


def handle_state_shape_name(handle_type: str) -> str:
    """The state Shape's name: the Handle type followed by ``StateDict``.

    The whole type name is kept, so the name cannot collide with a Shape a
    plugin names after its concept, and it ends in ``Dict`` like every Shape.
    """

    return f"{handle_type}{_STATE_SUFFIX}"


def _projected_type_texts(spec: HandleSpec) -> dict[str, str]:
    """Every display key the projection can emit, with its type text, in order."""

    types: dict[str, str] = {}
    for field in spec.state.projection.fields:
        if isinstance(field, HandleScalarProjection):
            types[field.display_key] = field.type_text
        elif isinstance(field, HandleFlagSummaryProjection):
            types[field.display_key] = "str"
        elif isinstance(field, HandleBoolProjection):
            types[field.display_key] = "bool"
        elif isinstance(field, HandleVectorSummaryProjection):
            types[field.display_key] = "str"
            types[field.count_key] = "int"
    return types


def handle_state_shape(spec: HandleSpec) -> ShapeDoc | None:
    """The Shape of ``project_local_handle_state(handle).details`` for ``spec``.

    ``None`` for a Handle that declares no projection. The description of a
    key and whether it is always present are read from ``spec.state``; a key
    the projection does not emit is refused there, so the Shape documents
    exactly what the projection can show.
    """

    types = _projected_type_texts(spec)
    if not types:
        return None
    descriptions = dict(spec.state.field_descriptions)
    unknown = (set(descriptions) | set(spec.state.always_present)) - set(types)
    if unknown:
        raise ValueError(
            "handle_state_shape: HandleStateSpec names a key the projection does "
            f"not emit; handle_type={spec.handle_type!r} unknown={sorted(unknown)!r} "
            f"projection_keys={tuple(types)!r}"
        )
    return ShapeDoc(
        name=handle_state_shape_name(spec.handle_type),
        summary=(
            f"What a {spec.handle_type} shows: its [Handles] row, "
            "state(), and what a method that changes it returns."
        ),
        fields=tuple(
            ShapeFieldDoc(
                name=key,
                type_text=type_text,
                description=descriptions.get(key, ""),
                required=key in spec.state.always_present,
            )
            for key, type_text in types.items()
        ),
        handle_state_of=spec.handle_type,
    )


__all__ = ["handle_state_shape", "handle_state_shape_name"]
