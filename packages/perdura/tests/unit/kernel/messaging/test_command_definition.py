from __future__ import annotations

import re
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.messaging.command import (
    ActorScope,
    Command,
    CommandDefinition,
    CommandDefinitionNotFoundError,
    CommandDefinitionRegistry,
    CommandRegistryClosedError,
    CommandRegistryError,
    FingerprintProjector,
    IdentityProjection,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict, ValidationError


@pytest.mark.parametrize("retired_scope", ["job", "task"])
def test_command_actor_scope_rejects_retired_execution_owners(retired_scope):
    with pytest.raises(ValueError):
        ActorScope(retired_scope)
    assert {scope.value for scope in ActorScope} == {"instance", "context"}


class _CreateTask(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    secret: str


class _FingerprintProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    secret_revision: str


class _TaskCreated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str


class _AppendEnvelopeInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    message_id: MessageId
    occurred_at: OccurredAt


class _EnvelopeOnlyInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    occurred_at: OccurredAt


class _State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    can_create: bool


def _fingerprint(data: BaseModel) -> BaseModel:
    command = _CreateTask.model_validate(data)
    return _FingerprintProjection(
        title=command.title,
        secret_revision="secret-revision-7",  # pragma: allowlist secret
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    _CreateTask.model_validate(data)
    return _State.model_validate(state).can_create


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _CreateTask.model_validate(data)
    _State.model_validate(state)
    return (
        Message(
            meta=MessageMeta(
                id=MessageId("message-created"),
                name=parse_message_name("task.created"),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("job-actor"),
                ),
                at=OccurredAt(1.0),
            ),
            data=_TaskCreated(title=command.title),
        ),
    )


def _definition() -> CommandDefinition:
    return CommandDefinition(
        name=CommandName("task.create"),
        actor_scope=ActorScope.CONTEXT,
        input_model=_CreateTask,
        fingerprint_projector=FingerprintProjector(
            projection_model=_FingerprintProjection,
            covered_input_fields=("title", "secret"),
            project=_fingerprint,
        ),
        authorizer=_authorize,
        decision=_decide,
        emitted_message_names=(parse_message_name("task.created"),),
    )


class _DynamicPolicy:
    def __call__(
        self,
        data: BaseModel,
        state: BaseModel,
        message: Message,
    ) -> bool:
        _CreateTask.model_validate(data)
        _State.model_validate(state)
        return message.meta.name == parse_message_name("task.created")


def test_command_definition_requires_one_emission_authority() -> None:
    static = _definition()

    dynamic = static.model_copy(
        update={
            "emitted_message_names": (),
            "dynamic_emitted_message_policy": _DynamicPolicy(),
        }
    )
    validated_dynamic = CommandDefinition.model_validate(dynamic)

    assert validated_dynamic.dynamic_emitted_message_policy is not None
    with pytest.raises(ValidationError, match="exactly one emitted Message authority"):
        CommandDefinition.model_validate(
            static.model_copy(
                update={"dynamic_emitted_message_policy": _DynamicPolicy()}
            )
        )
    with pytest.raises(ValidationError, match="exactly one emitted Message authority"):
        CommandDefinition.model_validate(
            static.model_copy(update={"emitted_message_names": ()})
        )


def test_dynamic_emission_policy_validates_decision_output() -> None:
    definition = _definition().model_copy(
        update={
            "emitted_message_names": (),
            "dynamic_emitted_message_policy": _DynamicPolicy(),
        }
    )
    registry = CommandDefinitionRegistry()
    registry.register(CommandDefinition.model_validate(definition))
    registry.close()

    assert registry.decide(_command(), _State(can_create=True))[0].meta.name == (
        parse_message_name("task.created")
    )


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


def test_command_registry_is_exact_closed_and_immutable() -> None:
    definition = _definition()
    registry = CommandDefinitionRegistry()
    registry.register(definition)
    registry.close()

    assert registry.resolve(CommandName("task.create")) is definition
    with pytest.raises(CommandDefinitionNotFoundError):
        registry.resolve(CommandName("task.create.extra"))
    with pytest.raises(CommandRegistryClosedError):
        registry.register(definition)


def test_command_registry_rejects_duplicate_command_authority_at_closure() -> None:
    registry = CommandDefinitionRegistry()
    registry.register(_definition())
    registry.register(_definition())

    with pytest.raises(CommandRegistryError, match=r"duplicate.*task.create"):
        registry.close()


def test_registry_closure_rejects_incomplete_fingerprint_coverage() -> None:
    incomplete = _definition().model_copy(
        update={
            "fingerprint_projector": FingerprintProjector(
                projection_model=_FingerprintProjection,
                covered_input_fields=("title",),
                project=_fingerprint,
            )
        }
    )
    registry = CommandDefinitionRegistry()
    registry.register(incomplete)

    with pytest.raises(CommandRegistryError, match=r"fingerprint.*secret"):
        registry.close()


def test_registry_closure_rejects_duplicate_fingerprint_coverage() -> None:
    duplicate = _definition().model_copy(
        update={
            "fingerprint_projector": FingerprintProjector(
                projection_model=_FingerprintProjection,
                covered_input_fields=("title", "secret", "title"),
                project=_fingerprint,
            )
        }
    )
    registry = CommandDefinitionRegistry()
    registry.register(duplicate)

    with pytest.raises(CommandRegistryError, match=r"fingerprint.*exactly once"):
        registry.close()


def test_command_definition_deeply_closes_input_and_projection_schemas() -> None:
    class PathInput(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        path: Path

    class MutableProjection(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        values: list[str]

    with pytest.raises(ValidationError, match="schema closure"):
        CommandDefinition(
            name=CommandName("task.path"),
            actor_scope=ActorScope.CONTEXT,
            input_model=PathInput,
            fingerprint_projector=FingerprintProjector(
                projection_model=_FingerprintProjection,
                covered_input_fields=("path",),
                project=_fingerprint,
            ),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(parse_message_name("task.created"),),
        )

    with pytest.raises(ValidationError, match="schema closure"):
        FingerprintProjector(
            projection_model=MutableProjection,
            covered_input_fields=("title", "secret"),
            project=_fingerprint,
        )


def test_fingerprint_runtime_rejects_a_different_projection_model() -> None:
    def wrong_projection(data: BaseModel) -> BaseModel:
        command = _CreateTask.model_validate(data)
        return _TaskCreated(title=command.title)

    registry = CommandDefinitionRegistry()
    registry.register(
        _definition().model_copy(
            update={
                "fingerprint_projector": FingerprintProjector(
                    projection_model=_FingerprintProjection,
                    covered_input_fields=("title", "secret"),
                    project=wrong_projection,
                )
            }
        )
    )
    registry.close()

    with pytest.raises(ValidationError):
        registry.fingerprint(_command())


@pytest.mark.parametrize("operation", ["fingerprint", "authorize", "decide"])
def test_command_operations_do_not_require_a_producer_version(operation: str) -> None:
    registry = CommandDefinitionRegistry()
    registry.register(_definition())
    registry.close()
    command = _command()

    if operation == "fingerprint":
        assert registry.fingerprint(command)
    elif operation == "authorize":
        assert registry.authorize(command, _State(can_create=True))
    else:
        assert registry.decide(command, _State(can_create=True))


def test_rfc8785_fingerprint_is_stable_and_secret_safe() -> None:
    registry = CommandDefinitionRegistry()
    registry.register(_definition())
    registry.close()

    first = registry.fingerprint(_command(secret="first plaintext"))
    repeated = registry.fingerprint(_command(secret="different plaintext"))
    changed = registry.fingerprint(_command(title="beta"))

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

    definition = _definition().model_copy(
        update={
            "input_model": NumericInput,
            "fingerprint_projector": default_fingerprint_projector(NumericInput),
        }
    )
    registry = CommandDefinitionRegistry()
    registry.register(definition)
    registry.close()
    first = Command(
        command_id=CommandId("numeric"),
        name=definition.name,
        data=NumericInput(value=value),
    )
    second = first.model_copy(update={"data": NumericInput(value=text)})
    assert registry.fingerprint(first) == registry.fingerprint(second)
    changed = first.model_copy(update={"data": NumericInput(value="different")})
    assert registry.fingerprint(first) != registry.fingerprint(changed)


def test_registry_authorizes_and_validates_declared_nonempty_emissions() -> None:
    registry = CommandDefinitionRegistry()
    registry.register(_definition())
    registry.close()
    command = _command()

    assert registry.authorize(command, _State(can_create=True))
    assert not registry.authorize(command, _State(can_create=False))
    messages = registry.decide(command, _State(can_create=True))
    assert tuple(message.meta.name for message in messages) == (
        parse_message_name("task.created"),
    )


def test_registry_rejects_undeclared_or_empty_decision_output() -> None:
    def empty_decision(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        _CreateTask.model_validate(data)
        _State.model_validate(state)
        return ()

    definition = _definition().model_copy(update={"decision": empty_decision})
    registry = CommandDefinitionRegistry()
    registry.register(definition)
    registry.close()

    with pytest.raises(CommandRegistryError, match="non-empty"):
        registry.decide(_command(), _State(can_create=True))

    def undeclared_decision(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        message = _decide(data, state)[0]
        return (
            message.model_copy(
                update={
                    "meta": message.meta.model_copy(
                        update={"name": parse_message_name("task.completed")}
                    )
                }
            ),
        )

    second_registry = CommandDefinitionRegistry()
    second_registry.register(
        _definition().model_copy(update={"decision": undeclared_decision})
    )
    second_registry.close()

    with pytest.raises(CommandRegistryError, match=r"undeclared.*task.completed"):
        second_registry.decide(_command(), _State(can_create=True))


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
