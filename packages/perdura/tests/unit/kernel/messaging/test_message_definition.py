from __future__ import annotations

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageDefinitionNotFoundError,
    MessageScope,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessagePresentation,
    MessagePresentationRegistration,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    NoRunAudience,
    WakeAlways,
)
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import (
    DefinitionInstallationError,
    DefinitionRegistryError,
    MessageDefinitionRegistry,
)
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, ValidationError


class _PayloadV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str


class _PayloadV2(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    priority: int


class _PublicationPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    package_id: str


class _State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int = 0


def _reduce_v1(state: BaseModel, message: Message) -> BaseModel:
    current = _State.model_validate(state)
    _PayloadV1.model_validate(message.data)
    return _State(count=current.count + 1)


def _reduce_v2(state: BaseModel, message: Message) -> BaseModel:
    current = _State.model_validate(state)
    _PayloadV2.model_validate(message.data)
    return _State(count=current.count + 2)


def _v1_definition(name: MessageName | None = None) -> MessageDefinition:
    return MessageDefinition(
        name=name or parse_message_name("plugin.example.notice"),
        scope=MessageScope.CONTEXT,
        payload=_PayloadV1,
        schema_version=SchemaVersion(1),
        reducer=_reduce_v1,
    )


def _v2_definition(name: MessageName | None = None) -> MessageDefinition:
    """A replacement current declaration for the same Message name."""

    return MessageDefinition(
        name=name or parse_message_name("plugin.example.notice"),
        scope=MessageScope.CONTEXT,
        payload=_PayloadV2,
        schema_version=SchemaVersion(2),
        reducer=_reduce_v2,
    )


def _publication_message(message_id: str = "publication-1") -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("context.plugin_bound"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("job-actor"),
            ),
            at=OccurredAt(1.0),
        ),
        data=_PublicationPayload(package_id="package-1"),
    )


class _ValidatedPublication:
    def __init__(
        self,
        *,
        message: Message,
        definitions: tuple[MessageDefinition, ...],
        presentations: tuple[MessagePresentationRegistration, ...] = (),
    ) -> None:
        self._message = message
        self._definitions = definitions
        self._presentations = presentations

    @property
    def message(self) -> Message:
        return self._message

    @property
    def definitions(self) -> tuple[MessageDefinition, ...]:
        return self._definitions

    @property
    def presentations(self) -> tuple[MessagePresentationRegistration, ...]:
        return self._presentations


def _bootstrap(
    definitions: tuple[MessageDefinition, ...],
) -> MessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    for definition in definitions:
        registry.register(definition)
    registry.close()
    return registry


def _project_payload(
    message: Message, context: AgentViewContext
) -> AgentVisibleMessageProjection:
    return AgentVisibleMessageProjection(data=message.data)


def _presentation(name: MessageName) -> MessagePresentationRegistration:
    return MessagePresentationRegistration(
        target=name,
        presentation=MessagePresentation(projector=_project_payload),
        visibility=MessageVisibility(
            audience=NoRunAudience(reason="Diagnostic only"), wake=WakeAlways()
        ),
    )


@pytest.mark.parametrize("current", [False, True])
@pytest.mark.parametrize("with_presentation", [False, True])
def test_republished_definitions_replace_their_presentation_atomically(
    current: bool, with_presentation: bool
) -> None:
    first = _v1_definition()
    unrelated = _v1_definition(parse_message_name("plugin.other.notice"))
    original = _presentation(first.name)
    retained = _presentation(unrelated.name)
    bootstrap = MessageDefinitionRegistry()
    for definition, registration in ((first, original), (unrelated, retained)):
        bootstrap.register(definition)
        bootstrap.register_presentation(
            registration.target,
            registration.presentation,
            owner=str(registration.target),
            visibility=registration.visibility,
        )
    bootstrap.close()
    resolver, installer = compose_effective_message_definition_registry(bootstrap)
    replacement = _presentation(first.name).model_copy(
        update={
            "visibility": MessageVisibility(
                audience=ContextBroadcastAudience(), wake=WakeAlways()
            )
        }
    )
    second = _v2_definition()
    presentations = (replacement,) if with_presentation else ()
    publication = _ValidatedPublication(
        message=_publication_message(),
        definitions=(second,),
        presentations=presentations,
    )
    installer.validate(publication)
    assert resolver.resolve_current(first.name) is first
    assert resolver.resolve_visibility(first.name) == original.visibility
    if current:
        installer.install_current(definitions=(second,), presentations=presentations)
        installer.install_current(definitions=(second,), presentations=presentations)
    else:
        installer.install(committed_position=LogPosition(1), publication=publication)
        with pytest.raises(DefinitionInstallationError, match="already installed"):
            installer.install(
                committed_position=LogPosition(2), publication=publication
            )
        with pytest.raises(DefinitionInstallationError, match="monotonic"):
            installer.install(
                committed_position=LogPosition(1),
                publication=_ValidatedPublication(
                    message=_publication_message("publication-2"),
                    definitions=(second,),
                    presentations=presentations,
                ),
            )
    assert resolver.resolve_current(first.name) is second
    assert resolver.has_presentation(first.name) == with_presentation
    if with_presentation:
        assert resolver.resolve_visibility(first.name) == replacement.visibility
    assert resolver.resolve_current(unrelated.name) is unrelated
    assert resolver.resolve_presentation(unrelated.name) is retained.presentation
    assert resolver.resolve_visibility(unrelated.name) == retained.visibility
    assert bootstrap.resolve_current(first.name) is first
    assert bootstrap.resolve_visibility(first.name) == original.visibility


@pytest.mark.parametrize("current", [False, True])
def test_duplicate_published_presentations_leave_the_snapshot_unchanged(
    current: bool,
) -> None:
    first = _v1_definition()
    resolver, installer = compose_effective_message_definition_registry(
        _bootstrap((first,))
    )
    registration = _presentation(first.name)
    with pytest.raises(ValueError, match="one presentation per Message"):
        if current:
            installer.install_current(
                definitions=(_v2_definition(),),
                presentations=(registration, registration),
            )
        else:
            installer.validate(
                _ValidatedPublication(
                    message=_publication_message(),
                    definitions=(_v2_definition(),),
                    presentations=(registration, registration),
                )
            )
    assert resolver.resolve_current(first.name) is first
    assert not resolver.has_presentation(first.name)


def test_bootstrap_rejects_two_definitions_sharing_one_name() -> None:
    """The registry invariant this change introduces: one object per name."""

    with pytest.raises(DefinitionRegistryError, match="duplicate"):
        _bootstrap((_v1_definition(), _v2_definition()))


def test_effective_resolver_is_stable_read_only_and_installs_atomically() -> None:
    first = _v1_definition()
    resolver, installer = compose_effective_message_definition_registry(
        _bootstrap((first,))
    )
    second = _v2_definition()
    publication = _ValidatedPublication(
        message=_publication_message(),
        definitions=(second,),
    )

    assert isinstance(resolver, EffectiveMessageDefinitionRegistry)
    assert not isinstance(_bootstrap((first,)), EffectiveMessageDefinitionRegistry)
    assert isinstance(installer, CommittedMessageDefinitionInstaller)
    assert isinstance(publication, ValidatedMessageDefinitionPublication)
    assert not hasattr(resolver, "register")
    assert not hasattr(resolver, "close")
    assert not hasattr(resolver, "extended")
    assert not hasattr(resolver, "replace")
    assert not hasattr(resolver, "install")

    installer.validate(publication)
    with pytest.raises(MessageDefinitionNotFoundError):
        resolver.resolve(first.name, SchemaVersion(2))
    installer.install(
        committed_position=LogPosition(4),
        publication=publication,
    )

    # Publishing replaces the exact declaration; its predecessor no longer resolves.
    assert resolver.resolve_current(first.name).schema_version == SchemaVersion(2)
    with pytest.raises(MessageDefinitionNotFoundError):
        resolver.resolve(first.name, SchemaVersion(1))
    assert resolver.resolve(first.name, SchemaVersion(2)) is second
    assert resolver.resolve(first.name, SchemaVersion(2)).reducer is _reduce_v2

    conflicting_publication = _ValidatedPublication(
        message=_publication_message("publication-2"),
        definitions=(
            _v2_definition(),
            _v2_definition(),
        ),
    )
    with pytest.raises(DefinitionRegistryError, match="duplicate"):
        installer.validate(conflicting_publication)

    other_name_publication = _ValidatedPublication(
        message=_publication_message("publication-3"),
        definitions=(_v1_definition(parse_message_name("plugin.example.other")),),
    )
    installer.install(
        committed_position=LogPosition(5),
        publication=other_name_publication,
    )

    assert resolver.resolve(
        parse_message_name("plugin.example.other"),
        SchemaVersion(1),
    ).name == parse_message_name("plugin.example.other")
    with pytest.raises(MessageDefinitionNotFoundError):
        resolver.resolve(first.name, SchemaVersion(1))
    assert resolver.resolve(first.name, SchemaVersion(2)).reducer is _reduce_v2


def test_installer_requires_a_positive_monotonic_committed_position() -> None:
    resolver, installer = compose_effective_message_definition_registry(
        _bootstrap((_v1_definition(),))
    )
    second = _v2_definition()
    publication = _ValidatedPublication(
        message=_publication_message(),
        definitions=(second,),
    )

    with pytest.raises(DefinitionInstallationError, match="committed_position"):
        installer.install(
            committed_position=LogPosition(0),
            publication=publication,
        )

    invalid_publication = _ValidatedPublication(
        message=_publication_message().model_copy(
            update={
                "meta": _publication_message().meta.model_copy(
                    update={"name": parse_message_name("plugin.bound")}
                )
            }
        ),
        definitions=(second,),
    )
    with pytest.raises(DefinitionInstallationError, match=r"context\.plugin_bound"):
        installer.install(
            committed_position=LogPosition(1),
            publication=invalid_publication,
        )

    bypassed_payload = _PublicationPayload.model_construct(package_id=42)
    bypassed_message = Message.model_construct(
        meta=_publication_message().meta,
        data=bypassed_payload,
    )
    with pytest.raises(DefinitionInstallationError, match="deep revalidation"):
        installer.install(
            committed_position=LogPosition(2),
            publication=_ValidatedPublication(
                message=bypassed_message,
                definitions=(second,),
            ),
        )

    installer.install(
        committed_position=LogPosition(3),
        publication=publication,
    )

    with pytest.raises(DefinitionInstallationError, match="monotonic"):
        installer.install(
            committed_position=LogPosition(3),
            publication=_ValidatedPublication(
                message=_publication_message("publication-2"),
                definitions=(),
            ),
        )
    assert resolver.resolve_current(second.name) is second


def test_installer_permits_a_version_jump_and_supersedes_the_old_version() -> None:
    """A publication replaces the exact declaration without a version history."""

    first = _v1_definition()
    resolver, installer = compose_effective_message_definition_registry(
        _bootstrap((first,))
    )
    third = MessageDefinition(
        name=first.name,
        scope=MessageScope.CONTEXT,
        payload=_PayloadV2,
        schema_version=SchemaVersion(3),
        reducer=_reduce_v2,
    )

    installer.install(
        committed_position=LogPosition(2),
        publication=_ValidatedPublication(
            message=_publication_message(),
            definitions=(third,),
        ),
    )

    assert resolver.resolve_current(first.name) is third
    with pytest.raises(MessageDefinitionNotFoundError):
        resolver.resolve(first.name, SchemaVersion(1))


@pytest.mark.parametrize(
    ("removed_field", "removed_value"),
    [
        ("current_version", SchemaVersion(1)),
        ("upcasters", ()),
    ],
)
def test_definition_rejects_removed_version_and_upcaster_fields(
    removed_field: str,
    removed_value: object,
) -> None:
    valid_fields = {
        "name": parse_message_name("plugin.example.notice"),
        "scope": MessageScope.CONTEXT,
        "payload": _PayloadV1,
        "schema_version": SchemaVersion(1),
        "reducer": _reduce_v1,
    }

    with pytest.raises(ValidationError, match="extra_forbidden"):
        MessageDefinition.model_validate({**valid_fields, removed_field: removed_value})
