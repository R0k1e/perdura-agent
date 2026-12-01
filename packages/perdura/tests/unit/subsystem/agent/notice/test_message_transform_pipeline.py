from __future__ import annotations

import pytest
from helpers.message_visibility import CONTEXT_BROADCAST_TEST_VISIBILITY
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MediaRefBlock,
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _message(message_id: str, *, name: str = "test.visible") -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name(name),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:test"),
            ),
            at=OccurredAt(1.0),
        ),
        data=_Payload(text=message_id),
    )


class _Presenter:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        return AgentVisibleMessageProjection(data=message.data)


def _registries(
    *,
    names: tuple[str, ...] = ("test.visible",),
) -> tuple[object, MessageGuideContributionRegistry]:
    definitions = MessageDefinitionRegistry()
    presenter = _Presenter()
    presentation = MessagePresentation(projector=presenter)
    for name in names:
        target = parse_message_name(name)
        definitions.register(
            MessageDefinition(
                name=target,
                scope=MessageScope.CONTEXT,
                payload=_Payload,
                schema_version=SchemaVersion(1),
                reducer=_reduce,
            )
        )
        definitions.register_presentation(
            target,
            presentation,
            owner="test",
            visibility=CONTEXT_BROADCAST_TEST_VISIBILITY,
        )
    definitions.close()
    effective, _installer = compose_effective_message_definition_registry(definitions)
    return effective, MessageGuideContributionRegistry()


def test_presentation_and_multiple_guides_are_composed_deterministically() -> None:
    definitions, guides = _registries()
    target = parse_message_name("test.visible")
    guides.register(
        MessageGuideContribution(
            target=target,
            contributor_id="second",
            contributor=lambda group, context: ("second",),
            injection_rule="Runs when this Message is projected to the Agent; adds test guidance.",
        ),
        owner="z-owner",
    )
    guides.register(
        MessageGuideContribution(
            target=target,
            contributor_id="first",
            contributor=lambda group, context: ("first",),
            injection_rule="Runs when this Message is projected to the Agent; adds test guidance.",
        ),
        owner="a-owner",
    )

    visible = run_message_presentation_pipeline(
        ((SchemaVersion(1), _message("message-1")),),
        definitions=definitions,
        guide_registry=guides,
        context=AgentViewContext(),
    )

    assert visible[0].data == {"text": "message-1"}
    assert visible[0].guide == (
        "first",
        "second",
    )


def test_ineffective_owner_is_not_evaluated() -> None:
    definitions, guides = _registries()
    target = parse_message_name("test.visible")
    guides.register(
        MessageGuideContribution(
            target=target,
            contributor_id="excluded",
            contributor=lambda group, context: (_ for _ in ()).throw(RuntimeError()),
            injection_rule="Runs when this Message is projected to the Agent; adds test guidance.",
        ),
        owner="inactive",
    )

    visible = run_message_presentation_pipeline(
        ((SchemaVersion(1), _message("message-1")),),
        definitions=definitions,
        guide_registry=guides,
        context=AgentViewContext(),
        excluded_guide_owners=frozenset({"inactive"}),
    )

    assert visible[0].guide == ()


def test_duplicate_guide_text_is_rejected_with_owner_and_source_identity() -> None:
    definitions, guides = _registries()
    target = parse_message_name("test.visible")
    for owner in ("a", "b"):
        guides.register(
            MessageGuideContribution(
                target=target,
                contributor_id=owner,
                contributor=lambda group, context: ("duplicate",),
                injection_rule="Runs when this Message is projected to the Agent; adds test guidance.",
            ),
            owner=owner,
        )

    with pytest.raises(ValueError, match=r"owner='b'.*message_id"):
        run_message_presentation_pipeline(
            ((SchemaVersion(1), _message("message-1")),),
            definitions=definitions,
            guide_registry=guides,
            context=AgentViewContext(),
        )


def test_presenter_without_media_yields_an_empty_media_tuple() -> None:
    """Every existing `project()` implementation returns no `media=` argument;
    the projected `AgentVisibleMessage` must still default to an empty media
    tuple untouched."""

    definitions, guides = _registries()

    visible = run_message_presentation_pipeline(
        ((SchemaVersion(1), _message("message-1")),),
        definitions=definitions,
        guide_registry=guides,
        context=AgentViewContext(),
    )

    assert visible[0].media == ()


def test_projection_media_threads_through_to_the_visible_message() -> None:
    """A `project()` that emits ordered `media_ref` blocks on its projection
    must see those exact blocks, in order, on the resulting
    `AgentVisibleMessage.media` -- the destination the pipeline must fill."""

    first_block = MediaRefBlock(
        source_path="artifact/first.png",
        resource_id="resource:shown",
        path="artifact/first.png",
        media_type="image/png",
        sha256="a" * 64,
    )
    second_block = MediaRefBlock(
        source_path="artifact/second.png",
        resource_id="resource:shown",
        path="artifact/second.png",
        media_type="image/png",
        sha256="b" * 64,
    )

    class _MediaPresenter:
        def __call__(
            self,
            message: Message,
            context: AgentViewContext,
        ) -> AgentVisibleMessageProjection:
            del context
            return AgentVisibleMessageProjection(
                data=message.data,
                media=(first_block, second_block),
            )

    definitions = MessageDefinitionRegistry()
    target = parse_message_name("test.visible")
    definitions.register(
        MessageDefinition(
            name=target,
            scope=MessageScope.CONTEXT,
            payload=_Payload,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    definitions.register_presentation(
        target,
        MessagePresentation(projector=_MediaPresenter()),
        owner="test",
        visibility=CONTEXT_BROADCAST_TEST_VISIBILITY,
    )
    definitions.close()
    effective, _installer = compose_effective_message_definition_registry(definitions)

    visible = run_message_presentation_pipeline(
        ((SchemaVersion(1), _message("message-1")),),
        definitions=effective,
        guide_registry=MessageGuideContributionRegistry(),
        context=AgentViewContext(),
    )

    assert visible[0].media == (first_block, second_block)


def test_projector_may_drop_one_message_without_merging_neighbor_identity() -> None:
    _definitions, guides = _registries()

    def drop_first(
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection | None:
        del context
        if message.meta.id == MessageId("message-1"):
            return None
        return _Presenter()(message, AgentViewContext())

    raw = MessageDefinitionRegistry()
    target = parse_message_name("test.visible")
    raw.register(
        MessageDefinition(
            name=target,
            scope=MessageScope.CONTEXT,
            payload=_Payload,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    raw.register_presentation(
        target,
        MessagePresentation(projector=drop_first),
        owner="test",
        visibility=CONTEXT_BROADCAST_TEST_VISIBILITY,
    )
    raw.close()
    effective, _installer = compose_effective_message_definition_registry(raw)

    visible = run_message_presentation_pipeline(
        (
            (SchemaVersion(1), _message("message-1")),
            (SchemaVersion(1), _message("message-2")),
        ),
        definitions=effective,
        guide_registry=guides,
        context=AgentViewContext(),
    )

    assert tuple(item.meta.message_id for item in visible) == (MessageId("message-2"),)
