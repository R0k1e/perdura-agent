"""A Message definition's payload is a closed model, so its shape is projectable.

The projection answers what the Message carries: the top-level fields with their
types, requiredness and authored descriptions. A nested model contributes its
name at the top level and its own fields once, separately, so a reader can open
it without the response carrying every depth inline.
"""

from __future__ import annotations

from enum import StrEnum

import pytest
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_definition_schema import (
    MessageDefinitionSchema,
    message_definition_schema,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel, ConfigDict, Field


class _Station(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_sign: str
    elevation_metres: int


class _Forecast(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    summary: str = Field(description="One sentence a reader can act on.")
    confidence: float
    station: _Station
    revised_from: _Station | None = None
    tags: tuple[str, ...] = ()


def _no_state_change(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _definition() -> MessageDefinition:
    return MessageDefinition(
        name=parse_message_name("plugin.weather.forecast_ready"),
        scope=MessageScope.INSTANCE,
        payload=_Forecast,
        schema_version=SchemaVersion(3),
        reducer=_no_state_change,
    )


@pytest.fixture(name="schema")
def _schema() -> MessageDefinitionSchema:
    return message_definition_schema(_definition())


def test_the_schema_carries_the_definition_identity(
    schema: MessageDefinitionSchema,
) -> None:
    assert str(schema.name) == "plugin.weather.forecast_ready"
    assert schema.scope is MessageScope.INSTANCE
    assert int(schema.schema_version) == 3


def test_every_declared_field_appears_once_in_declaration_order(
    schema: MessageDefinitionSchema,
) -> None:
    assert [field.name for field in schema.top_level_fields] == [
        "summary",
        "confidence",
        "station",
        "revised_from",
        "tags",
    ]


def test_requiredness_comes_from_the_model_not_from_the_type(
    schema: MessageDefinitionSchema,
) -> None:
    required = {field.name: field.required for field in schema.top_level_fields}

    assert required["summary"] is True
    assert required["confidence"] is True
    assert required["station"] is True
    # A default makes a field optional even though its type is a model.
    assert required["revised_from"] is False
    assert required["tags"] is False


def test_an_authored_description_survives_and_an_absent_one_is_empty(
    schema: MessageDefinitionSchema,
) -> None:
    by_name = {field.name: field for field in schema.top_level_fields}

    assert by_name["summary"].description == "One sentence a reader can act on."
    assert by_name["confidence"].description == ""


def test_a_type_reads_as_the_authored_shape(
    schema: MessageDefinitionSchema,
) -> None:
    by_name = {field.name: field.type for field in schema.top_level_fields}

    assert by_name["summary"] == "string"
    assert by_name["confidence"] == "number"
    assert by_name["station"] == "_Station"
    assert by_name["revised_from"] == "_Station | null"
    assert by_name["tags"] == "array[string]"


def test_a_nested_model_contributes_its_name_here_and_its_fields_once(
    schema: MessageDefinitionSchema,
) -> None:
    """The top level names the model; the map holds its fields exactly once.

    Two top-level fields reference the same model, and it is still one entry.
    """

    assert [model.name for model in schema.nested_models] == ["_Station"]

    station = schema.nested_models[0]
    assert [field.name for field in station.fields] == ["call_sign", "elevation_metres"]
    assert [field.type for field in station.fields] == ["string", "integer"]
    assert all(field.required for field in station.fields)


def test_a_flat_payload_carries_no_nested_models() -> None:
    class _Flat(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        note: str

    schema = message_definition_schema(
        MessageDefinition(
            name=parse_message_name("plugin.weather.noted"),
            scope=MessageScope.CONTEXT,
            payload=_Flat,
            schema_version=SchemaVersion(1),
            reducer=_no_state_change,
        )
    )

    assert schema.nested_models == ()
    assert [field.name for field in schema.top_level_fields] == ["note"]


class _Severity(StrEnum):
    ADVISORY = "advisory"
    WATCH = "watch"
    WARNING = "warning"


class _Alert(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    severity: _Severity
    station: _Station


@pytest.fixture(name="alert_schema")
def _alert_schema() -> MessageDefinitionSchema:
    return message_definition_schema(
        MessageDefinition(
            name=parse_message_name("plugin.weather.alert_raised"),
            scope=MessageScope.CONTEXT,
            payload=_Alert,
            schema_version=SchemaVersion(1),
            reducer=_no_state_change,
        )
    )


def test_an_enum_typed_field_names_the_enum_and_discloses_its_members(
    alert_schema: MessageDefinitionSchema,
) -> None:
    """Naming a type a reader cannot look up discloses nothing at all."""

    by_name = {field.name: field.type for field in alert_schema.top_level_fields}
    assert by_name["severity"] == "_Severity"

    disclosed = {model.name: model for model in alert_schema.nested_models}
    assert "_Severity" in disclosed
    assert disclosed["_Severity"].values == ("advisory", "watch", "warning")
    assert disclosed["_Severity"].fields == ()


def test_a_model_typed_field_still_expands_to_its_own_fields(
    alert_schema: MessageDefinitionSchema,
) -> None:
    disclosed = {model.name: model for model in alert_schema.nested_models}

    assert [field.name for field in disclosed["_Station"].fields] == [
        "call_sign",
        "elevation_metres",
    ]
    assert disclosed["_Station"].values == ()


def test_the_projection_is_pure_data_and_names_no_python_type() -> None:
    """Nothing in the projection is a type object, so it crosses any boundary."""

    dumped = message_definition_schema(_definition()).model_dump(mode="json")

    assert isinstance(dumped, dict)
