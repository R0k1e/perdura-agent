"""The structural digest changes exactly when a persisted shape changes."""

from enum import StrEnum, unique
from typing import Annotated, Literal, NewType, Protocol

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.json_migration import SequenceWalk
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.reducer import EndpointProjection
from perdura.kernel.context.work.models import WorkItemRecord
from perdura.kernel.messaging.payload_digest import (
    field_paths,
    field_paths_digest,
    render_structure,
    structure_digest,
)
from perdura.kernel.run.models import RunRecord
from pydantic import BaseModel, ConfigDict, Field, create_model


class _ModelBuilder(Protocol):
    def __call__(
        self,
        model_name: str,
        /,
        *,
        __config__: ConfigDict,
        **field_definitions: tuple[object, object],
    ) -> type[BaseModel]: ...


_build_model: _ModelBuilder = create_model

Identifier = NewType("Identifier", str)


@unique
class Colour(StrEnum):
    RED = "red"
    BLUE = "blue"


class Nested(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    inner: int


class Sample(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    identity: Identifier
    kind: Literal[Colour.RED] = Colour.RED
    colour: Colour
    nested: Nested
    optional_nested: Nested | None = None
    tags: tuple[str, ...] = ()
    bounded: Annotated[int, Field(ge=1)] = 1


class Recursive(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    child: "Recursive | None" = None


class Entry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    count: int | None = None


class Container(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: tuple[Entry, ...] = ()
    nested: Nested | None = None
    opaque: dict[str, object] = {}


def test_field_paths_name_every_declared_field_including_list_elements() -> None:
    """A path is what a migration removes, so a field inside a list is one too."""

    assert field_paths(Container) == frozenset(
        {
            ("entries",),
            ("entries", SequenceWalk.EACH_ELEMENT, "name"),
            ("entries", SequenceWalk.EACH_ELEMENT, "count"),
            ("nested",),
            ("nested", "inner"),
            ("opaque",),
        }
    )


def test_field_paths_stop_where_the_declared_shape_stops() -> None:
    """An opaque JSON object declares no fields, so nothing below it is a path."""

    assert not any(
        len(path) > 1 and path[0] == "opaque" for path in field_paths(Container)
    )


def test_field_paths_terminate_on_a_recursive_model() -> None:
    assert field_paths(Recursive) == frozenset({("child",)})


def test_field_paths_digest_is_order_independent() -> None:
    paths = field_paths(Container)

    assert field_paths_digest(paths) == field_paths_digest(
        frozenset(reversed(list(paths)))
    )
    assert field_paths_digest(paths) != field_paths_digest(paths - {("nested",)})


def test_digest_is_deterministic_across_repeated_computation() -> None:
    assert structure_digest(Sample) == structure_digest(Sample)


@pytest.mark.parametrize(
    "payload_model",
    (EndpointProjection, PostedCommunicationMessage, RunRecord, WorkItemRecord),
)
def test_a_real_persisted_model_renders_no_process_local_identity(
    payload_model: type[BaseModel],
) -> None:
    """A digest that varies per process would make the invariant unusable.

    Validator metadata carries function objects whose default repr embeds a
    memory address, which is the one way this rendering can stop being
    reproducible between runs of an unchanged model.
    """

    render_structure(payload_model)

    assert structure_digest(payload_model) == structure_digest(payload_model)


def test_digest_expands_nested_models_enums_unions_and_containers() -> None:
    rendered = render_structure(Sample)

    assert "model(inner:required=type(int))" in rendered
    assert "enum(member('blue'),member('red'))" in rendered
    assert "literal(member('red'))" in rendered
    assert "newtype(Identifier," in rendered
    assert "tuple[" in rendered
    assert "union(" in rendered


def test_digest_terminates_on_a_recursive_model() -> None:
    assert "<recursive>" in render_structure(Recursive)


def test_digest_ignores_the_model_name_and_module() -> None:
    renamed = _build_model(
        "RenamedSample",
        __config__=ConfigDict(frozen=True, extra="forbid"),
        **{name: (info.annotation, info) for name, info in Sample.model_fields.items()},
    )

    assert structure_digest(renamed) == structure_digest(Sample)


def test_digest_changes_when_a_field_is_removed() -> None:
    reduced = _build_model(
        "Reduced",
        __config__=ConfigDict(frozen=True, extra="forbid"),
        **{
            name: (info.annotation, info)
            for name, info in Sample.model_fields.items()
            if name != "tags"
        },
    )

    assert structure_digest(reduced) != structure_digest(Sample)


def test_digest_changes_when_a_nested_model_changes_shape() -> None:
    class ChangedNested(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        inner: str

    class Outer(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        nested: Nested

    class ChangedOuter(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        nested: ChangedNested

    assert structure_digest(Outer) != structure_digest(ChangedOuter)


def test_digest_changes_when_a_field_becomes_optional() -> None:
    class Required(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: int

    class Optional(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: int = 0

    assert structure_digest(Required) != structure_digest(Optional)


def test_digest_changes_when_a_constraint_tightens() -> None:
    class Loose(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: str

    class Tight(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        value: Annotated[str, Field(min_length=1)]

    assert structure_digest(Loose) != structure_digest(Tight)


_FIELD_NAMES = st.text(alphabet="abcdefg", min_size=1, max_size=4)
_FIELD_TYPES = st.sampled_from((int, str, bool, float))


def _model_from(fields: dict[str, type]) -> type[BaseModel]:
    return _build_model(
        "Generated",
        __config__=ConfigDict(frozen=True, extra="forbid"),
        **{name: (annotation, ...) for name, annotation in fields.items()},
    )


@given(st.dictionaries(_FIELD_NAMES, _FIELD_TYPES, min_size=1, max_size=6))
def test_identical_field_structures_digest_identically(
    fields: dict[str, type],
) -> None:
    assert structure_digest(_model_from(fields)) == structure_digest(
        _model_from(dict(reversed(list(fields.items()))))
    )


@given(
    st.dictionaries(_FIELD_NAMES, _FIELD_TYPES, min_size=1, max_size=6),
    _FIELD_NAMES,
    _FIELD_TYPES,
)
def test_adding_a_field_changes_the_digest(
    fields: dict[str, type],
    extra_name: str,
    extra_type: type,
) -> None:
    if extra_name in fields:
        return
    extended = {**fields, extra_name: extra_type}

    assert structure_digest(_model_from(fields)) != structure_digest(
        _model_from(extended)
    )


@given(st.dictionaries(_FIELD_NAMES, st.just(int), min_size=1, max_size=6))
def test_retyping_a_field_changes_the_digest(fields: dict[str, type]) -> None:
    name = sorted(fields)[0]
    retyped = {**fields, name: str}

    assert structure_digest(_model_from(fields)) != structure_digest(
        _model_from(retyped)
    )
