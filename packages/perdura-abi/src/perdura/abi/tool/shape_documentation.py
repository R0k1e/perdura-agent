"""Fallback field docs for public complex argument and result shapes."""

from __future__ import annotations

import re
from collections.abc import Mapping

from perdura.abi.tool.module_documentation import display_signature
from pydantic import BaseModel, ConfigDict, Field


class ShapeFieldDoc(BaseModel):
    """One fallback-documented field in a public structural payload.

    Agent-facing signatures must already be directly callable on first read.
    These field docs exist only for low-frequency ``man()`` fallback detail,
    never as a requirement that the agent learn a project-local shape name
    before making the first call. If an ``InputField``-style or
    ``ChoiceOption``-style fragment is needed to build the first payload, that
    fragment belongs inline in the public signature first.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    type_text: str
    description: str
    required: bool = True


class ShapeDoc(BaseModel):
    """One fallback field-doc group shown by ``man()``.

    The ``name`` groups related fallback details inside ``man()``. It is not a
    public requirement that agent-visible signatures refer to that local type
    name. Shape docs may explain a structural fragment after the fact, but they
    must not be the first place where the agent learns what to pass.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    summary: str = ""
    fields: tuple[ShapeFieldDoc, ...] = Field(default_factory=tuple)
    handle_state_of: str = ""
    """The Handle type whose state this Shape is, when it is one.

    A Handle's state Shape stays named in every rendered signature and is
    defined once in that Handle's block; every other Shape is expanded inline.
    """
    extends: str = ""
    """The Handle state Shape this Shape adds its fields to, when it does.

    Such a Shape also names its Handle in ``handle_state_of``: it stays named
    in every signature and is defined once, under that state Shape, as
    ``Name = {**State, ...}``, so the state's fields are written once.
    """


def inline_shape_text(shape: ShapeDoc) -> str:
    """Render one ShapeDoc as the inline structural type text of a signature.

    A public signature states its payload structure inline so the first call
    needs no second lookup, while the ShapeDoc carries the per-field prose that
    a type text cannot. Rendering the inline text from the same ShapeDoc keeps
    one authority for which fields exist, what they are typed as, and which are
    optional.

    Field names are always literal keys of a plain returned dict (never a
    Handle constructor's positional identity fields, which use a different
    ``TypeName(field: type, ...)`` spelling), so they are quoted here: a
    quoted key is unambiguous ``result["field"]`` dict-subscript notation,
    while an unquoted brace fragment reads the same whether the real runtime
    value is a dict or an object with attribute access.
    """

    if not shape.fields:
        raise ValueError(
            f"inline_shape_text: ShapeDoc[{shape.name!r}] documents no field, so it "
            "cannot render an inline structural type"
        )
    rendered = ", ".join(
        f'"{field.name}": {field.type_text}'
        if field.required
        else f'"{field.name}"?: {field.type_text}'
        for field in shape.fields
    )
    return f"{{{rendered}}}"


def inline_shape_parameter_text(shape: ShapeDoc) -> str:
    """Render one ShapeDoc as the inline structural type text of a parameter.

    A parameter is constructed at the call site rather than read back by key,
    so it is written the way the Shapes region writes a field: a bare
    identifier key, and ``NotRequired[T]`` for an optional one -- never
    :func:`inline_shape_text`'s quoted-key ``"field"?: T`` notation, which
    reads as the ``result["field"]`` subscript access a parameter a caller
    builds is never read through.
    """

    if not shape.fields:
        raise ValueError(
            f"inline_shape_parameter_text: ShapeDoc[{shape.name!r}] documents no "
            "field, so it cannot render an inline structural type"
        )
    rendered = ", ".join(
        f"{field.name}: {field.type_text}"
        if field.required
        else f"{field.name}: NotRequired[{field.type_text}]"
        for field in shape.fields
    )
    return f"{{{rendered}}}"


_SHAPE_NAME_TOKEN = re.compile(r"\b[A-Z][A-Za-z0-9_]*\b")

# A name that stays a name in an expanded signature because it is opaque: the
# Agent passes it on and never reads into it.
_OPAQUE_INLINE_EXCLUSIONS: frozenset[str] = frozenset({"OpaqueSecretRef"})


def shape_definition_lines(shape: ShapeDoc) -> tuple[str, ...]:
    """The opening lines ``man("Name")`` prints for one Shape.

    Every Shape documents a plain dict, so the definition is the inline
    ``{"key": type, ...}`` text and one generated sentence says the value is read
    by key. The sentence is generated here, once, rather than authored on each
    Shape, so no Shape can leave it out or word it differently.
    """

    if not shape.fields:
        return (shape.name, "Plain dict, read by key.")
    if shape.extends:
        added = inline_shape_text(shape)[1:]
        return (f"{shape.name} = {{**{shape.extends}, {added}",)
    first_field = shape.fields[0].name
    return (
        f"{shape.name} = {inline_shape_text(shape)}",
        f'Plain dict, read by key: value["{first_field}"].',
    )


def signature_with_inline_shapes(
    signature: str,
    shape_docs: Mapping[str, ShapeDoc],
) -> str:
    """Rewrite named Shape returns in ``signature`` via ``inline_shape_text``.

    The one function that turns a Shape name in a signature into the text the
    Agent reads, on every path. A Handle's own state Shape
    (``ShapeDoc.handle_state_of``) stays named: it is defined once in that
    Handle's block, and only that Handle's methods may return it. A returned dict is written ``{"key": type, ...}`` on every
    Agent-visible path, so the first call needs no second lookup and the
    quoted keys state which access form is correct. ``OpaqueSecretRef`` stays an
    opaque name. Nested Shape names inside a field's type text expand the same
    way. Handle type names are not ShapeDocs and are left intact. Parameter
    positions are never rewritten: a parameter is built at the call site.
    """

    displayed = display_signature(signature)
    if "->" not in displayed:
        return displayed
    prefix, arrow, return_text = displayed.rpartition("->")
    return (
        f"{prefix}{arrow} "
        f"{_inline_type_text(return_text.strip(), shape_docs, frozenset())}"
    )


def _inline_type_text(
    type_text: str,
    shape_docs: Mapping[str, ShapeDoc],
    seen: frozenset[str],
) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(0)
        if name in _OPAQUE_INLINE_EXCLUSIONS or name in seen:
            return name
        shape = shape_docs.get(name)
        if shape is None or not shape.fields or shape.handle_state_of:
            return name
        nested_seen = seen | {name}
        expanded = ShapeDoc(
            name=shape.name,
            summary=shape.summary,
            fields=tuple(
                ShapeFieldDoc(
                    name=field.name,
                    type_text=_inline_type_text(
                        field.type_text, shape_docs, nested_seen
                    ),
                    description=field.description,
                    required=field.required,
                )
                for field in shape.fields
            ),
        )
        return inline_shape_text(expanded)

    return _SHAPE_NAME_TOKEN.sub(replace, type_text)


def shape_doc_from_model(
    model: type[BaseModel],
    *,
    name: str,
    summary: str,
    descriptions: Mapping[str, str],
    type_text: Mapping[str, str],
) -> ShapeDoc:
    """Build owned field inventory from one frozen Pydantic result model.

    The model owns field names, order, and requiredness.  Human prose and the
    Agent-facing type spelling remain explicit because neither can be recovered
    losslessly from Python annotations (notably for JSON protocol values).
    Driver-only or externally-defined shapes continue to use ``ShapeDoc``
    directly; owned result shapes must use this helper so a stale field cannot
    survive beside the producer model.
    """

    model_fields = tuple(model.model_fields)
    description_fields = tuple(descriptions)
    type_fields = tuple(type_text)
    if set(description_fields) != set(model_fields):
        raise ValueError(
            "shape_doc_from_model: descriptions must cover exactly the model "
            f"fields; model={model.__name__!r} model_fields={model_fields!r} "
            f"description_fields={description_fields!r}"
        )
    if set(type_fields) != set(model_fields):
        raise ValueError(
            "shape_doc_from_model: type_text must cover exactly the model fields; "
            f"model={model.__name__!r} model_fields={model_fields!r} "
            f"type_fields={type_fields!r}"
        )
    fields = tuple(
        ShapeFieldDoc(
            name=field_name,
            type_text=type_text[field_name],
            description=descriptions[field_name],
            required=model.model_fields[field_name].is_required(),
        )
        for field_name in model_fields
    )
    return ShapeDoc(name=name, summary=summary, fields=fields)


__all__ = [
    "ShapeDoc",
    "ShapeFieldDoc",
    "inline_shape_parameter_text",
    "inline_shape_text",
    "shape_definition_lines",
    "shape_doc_from_model",
    "signature_with_inline_shapes",
]
