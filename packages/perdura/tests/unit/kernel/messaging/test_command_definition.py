"""A Command is closed validated data, identified by its content and not its append."""

from __future__ import annotations

import re

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.kernel.messaging.command import (
    Command,
    CommandDefinitionNotFoundError,
    CommandRegistryError,
    IdentityProjection,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.row_commands import execute_command, row_command
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, ValidationError


class _CreateTask(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    secret: str


class _AppendEnvelopeInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    message_id: MessageId
    occurred_at: OccurredAt


class _EnvelopeOnlyInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    occurred_at: OccurredAt


def _writes_nothing(tx, data: BaseModel) -> None:
    del tx, data


def _command(
    *,
    title: str = "alpha",
    secret: str = "plaintext",
) -> Command:
    return Command(
        command_id=CommandId("command-1"),
        name=CommandName("task.create"),
        data=_CreateTask(title=title, secret=secret),
    )


def test_command_is_closed_frozen_and_carries_validated_model_data() -> None:
    command = _command()

    assert command.model_dump(mode="json") == {
        "command_id": "command-1",
        "name": "task.create",
        "data": {"title": "alpha", "secret": "plaintext"},  # pragma: allowlist secret
    }

    with pytest.raises(ValidationError, match="frozen_instance"):
        command.__setattr__("name", CommandName("task.rename"))
    with pytest.raises(ValidationError):
        Command.model_validate(
            {
                "command_id": "command-1",
                "name": "task.create",
                "data": {"title": "raw"},
            }
        )


async def test_an_unknown_command_name_is_refused_before_the_store() -> None:
    commands = {CommandName("task.create"): row_command(_CreateTask, _writes_nothing)}
    unknown = _command().model_copy(update={"name": CommandName("task.create.extra")})

    with pytest.raises(CommandDefinitionNotFoundError):
        await execute_command(None, commands, unknown, lambda *_: None)


def test_rfc8785_fingerprint_is_stable_and_follows_the_content() -> None:
    definition = row_command(_CreateTask, _writes_nothing)

    first = definition.fingerprint(_command(secret="first"))
    repeated = definition.fingerprint(_command(secret="first"))
    changed = definition.fingerprint(_command(title="beta", secret="first"))

    assert first == repeated
    assert first != changed
    assert re.fullmatch(r"[0-9a-f]{64}", first)


@pytest.mark.parametrize(
    "value, text",
    [
        (9223372036854775807, "9223372036854775807"),
        (-9007199254740992, "-9007199254740992"),
        (float("inf"), "inf"),
    ],
)
def test_fingerprint_textifies_numbers_outside_rfc8785_domain(value, text) -> None:
    class NumericInput(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")
        value: int | float | str

    definition = row_command(NumericInput, _writes_nothing)
    name = CommandName("task.create")
    first = Command(
        command_id=CommandId("numeric"),
        name=name,
        data=NumericInput(value=value),
    )
    second = first.model_copy(update={"data": NumericInput(value=text)})
    assert definition.fingerprint(first) == definition.fingerprint(second)
    changed = first.model_copy(update={"data": NumericInput(value="different")})
    assert definition.fingerprint(first) != definition.fingerprint(changed)


@given(title=st.text(), secret=st.text())
def test_identity_projection_returns_model_equal_input(title: str, secret: str) -> None:
    """IdentityProjection keeps every field: the projected model equals the input."""
    original = _CreateTask(title=title, secret=secret)
    projected = IdentityProjection(_CreateTask)(original)
    assert projected == original


@given(
    title=st.text(),
    first_message_id=st.text(min_size=1).filter(lambda value: bool(value.strip())),
    second_message_id=st.text(min_size=1).filter(lambda value: bool(value.strip())),
    first_occurred_at=st.floats(
        allow_nan=False,
        allow_infinity=False,
        min_value=0,
        max_value=1_000_000,
    ),
    second_occurred_at=st.floats(
        allow_nan=False,
        allow_infinity=False,
        min_value=0,
        max_value=1_000_000,
    ),
)
def test_default_fingerprint_projector_excludes_append_envelope_property(
    title: str,
    first_message_id: str,
    second_message_id: str,
    first_occurred_at: float,
    second_occurred_at: float,
) -> None:
    projector = default_fingerprint_projector(_AppendEnvelopeInput)
    first_input = _AppendEnvelopeInput(
        title=title,
        message_id=MessageId(first_message_id),
        occurred_at=OccurredAt(first_occurred_at),
    )
    second_input = _AppendEnvelopeInput(
        title=title,
        message_id=MessageId(second_message_id),
        occurred_at=OccurredAt(second_occurred_at),
    )

    assert projector.project_input(first_input) == projector.project_input(second_input)
    definition = row_command(_AppendEnvelopeInput, _writes_nothing)
    name = CommandName("task.create")
    assert definition.fingerprint(
        Command(command_id=CommandId("one"), name=name, data=first_input)
    ) == definition.fingerprint(
        Command(command_id=CommandId("one"), name=name, data=second_input)
    )


def test_default_fingerprint_projector_builds_closed_reduced_projection_model() -> None:
    projector = default_fingerprint_projector(_AppendEnvelopeInput)

    assert tuple(projector.projection_model.model_fields) == ("title",)
    assert projector.covered_input_fields == ("title", "message_id", "occurred_at")
    assert projector.project_input(
        _AppendEnvelopeInput(
            title="alpha",
            message_id=MessageId("append-1"),
            occurred_at=OccurredAt(1.0),
        )
    ).model_dump(mode="json") == {"title": "alpha"}


def test_default_fingerprint_projector_rejects_envelope_only_input_model() -> None:
    with pytest.raises(CommandRegistryError, match="_EnvelopeOnlyInput"):
        default_fingerprint_projector(_EnvelopeOnlyInput)


def test_default_fingerprint_projector_keeps_identity_for_models_without_envelope() -> (
    None
):
    projector = default_fingerprint_projector(_CreateTask)
    input_data = _CreateTask(title="alpha", secret="plaintext")

    assert projector.projection_model is _CreateTask
    assert projector.project_input(input_data) == input_data
