from __future__ import annotations

from enum import StrEnum

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentContentBlockKind,
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMemoryHit,
    AgentVisibleMessageMeta,
    AgentVisibleMessageProjection,
    MediaRefBlock,
)
from perdura.abi.notice.message_visibility import (
    ChannelMemberAudience,
    ContextBroadcastAudience,
    DeliveryOriginRunAudience,
    FixedLane,
    LanePolicy,
    MessageAudience,
    MessageVisibility,
    NoRunAudience,
    OperationOriginRunAudience,
    OwnerContextAudience,
    OwnRunAudience,
    ProducingStepLane,
    WakeAlways,
    WakeNever,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict, ValidationError


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


class _MutablePayload(BaseModel):
    text: str


_CONTEXT_BROADCAST_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    wake=WakeAlways(),
)
_CONTEXT_ID = ContextId("memory-context")


def _message(message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("test.visible"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:test"),
            ),
            at=OccurredAt(1.0),
        ),
        data=_Payload(text=message_id),
    )


def test_transform_value_models_are_frozen_and_extra_forbidden() -> None:
    message = _message("message-1")
    context = AgentViewContext()
    visible = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=message.meta.id,
            name=message.meta.name,
            source=message.meta.source,
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=_Payload(text="visible"),
        guide=("Inspect the message.",),
    )

    with pytest.raises(ValidationError):
        AgentViewContext.model_validate({"unknown": True})
    with pytest.raises(ValidationError):
        AgentVisibleMessage.model_validate(
            {**visible.model_dump(mode="python"), "unknown": True}
        )
    with pytest.raises(ValidationError):
        context.__setattr__("bounded_parent_previews", ())


def test_visible_data_normalizes_frozen_models_and_accepts_json_objects() -> None:
    message = _message("message-1")

    with pytest.raises(ValidationError, match="validated Pydantic model"):
        AgentViewContext.model_validate({"bounded_parent_previews": ({"text": "raw"},)})
    visible = AgentVisibleMessage.model_validate(
        {
            "meta": {
                "message_id": message.meta.id,
                "name": message.meta.name,
                "source": message.meta.source,
                "authority": MessageAuthority.RUNTIME,
                "at": "1970-01-01T00:00:01+00:00",
            },
            "data": {"text": "raw"},
        }
    )
    assert visible.data == {"text": "raw"}
    restored = AgentVisibleMessage.model_validate(visible.model_dump(mode="json"))
    assert restored == visible
    with pytest.raises(ValidationError, match="requires one JSON object"):
        AgentVisibleMessage(
            meta=visible.meta,
            data=["not", "an", "object"],
        )
    with pytest.raises(ValidationError, match="expected a frozen Pydantic model"):
        AgentVisibleMessage(
            meta=AgentVisibleMessageMeta(
                message_id=message.meta.id,
                name=message.meta.name,
                source=message.meta.source,
                authority=MessageAuthority.RUNTIME,
                at="1970-01-01T00:00:01+00:00",
            ),
            data=_MutablePayload(text="mutable"),
        )


def test_visible_message_serializes_models_to_the_same_json_object_shape() -> None:
    message = _message("message-1")
    visible = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=message.meta.id,
            name=message.meta.name,
            source=message.meta.source,
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=_Payload(text="visible"),
    )

    dumped = visible.model_dump(mode="json")

    assert set(dumped) == {"meta", "data", "guide", "memory", "media"}
    assert dumped["data"] == {"text": "visible"}


def test_agent_content_block_kind_serializes_to_the_exact_wire_strings() -> None:
    """`AgentContentBlockKind` is a `StrEnum`: it must keep emitting the exact
    `"text"`/`"media_ref"` discriminator strings every provider adapter parses,
    not some other repr.
    """

    assert AgentContentBlockKind.TEXT == "text"
    assert AgentContentBlockKind.MEDIA_REF == "media_ref"
    assert str(AgentContentBlockKind.TEXT) == "text"
    assert str(AgentContentBlockKind.MEDIA_REF) == "media_ref"

    block = MediaRefBlock(
        source_path="artifact/path.png",
        resource_id="resource:shown",
        path="artifact/path.png",
        media_type="image/png",
        sha256="a" * 64,
    )
    dumped = block.model_dump(mode="json")
    assert dumped["type"] == "media_ref"
    assert isinstance(dumped["type"], str)
    assert block.model_dump_json().startswith('{"type":"media_ref",')


def test_projection_media_defaults_empty_and_carries_ordered_blocks() -> None:
    """`AgentVisibleMessageProjection` is the projection-time contract a
    `project()` returns before guide assembly; it must default to no media so
    every existing untouched `project()` keeps working, and it must accept
    ordered `media_ref` blocks for a producer that emits them."""

    text_only = AgentVisibleMessageProjection(data={"text": "no media"})
    assert text_only.media == ()

    block = MediaRefBlock(
        source_path="artifact/path.png",
        resource_id="resource:shown",
        path="artifact/path.png",
        media_type="image/png",
        sha256="a" * 64,
    )
    with_media = AgentVisibleMessageProjection(
        data={"text": "has media"}, media=(block,)
    )
    assert with_media.media == (block,)

    with pytest.raises(ValidationError):
        AgentVisibleMessageProjection.model_validate(
            {**with_media.model_dump(mode="python"), "unknown": True}
        )
    with pytest.raises(ValidationError):
        with_media.__setattr__("media", ())


def test_memory_hit_is_frozen_extra_forbidden_and_rejects_non_finite_scores() -> None:
    hit = AgentVisibleMessageMemoryHit(
        context_id=_CONTEXT_ID,
        path="work/projects/perdura/okf-gaps",
        title="Prior guidance",
        excerpt="retry after a timeout",
        score=0.75,
    )

    with pytest.raises(ValidationError):
        hit.__setattr__("score", 0.9)
    with pytest.raises(ValidationError):
        AgentVisibleMessageMemoryHit.model_validate(
            {**hit.model_dump(mode="python"), "unknown": True}
        )
    with pytest.raises(ValidationError, match="non-empty"):
        AgentVisibleMessageMemoryHit(
            context_id=_CONTEXT_ID,
            path="",
            title="",
            excerpt="",
            score=0.5,
        )
    for non_finite in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError, match="finite"):
            AgentVisibleMessageMemoryHit(
                context_id=_CONTEXT_ID,
                path="work/projects/perdura/okf-gaps",
                title="",
                excerpt="",
                score=non_finite,
            )


def test_memory_hit_names_the_concept_by_path_and_carries_its_tags() -> None:
    hit = AgentVisibleMessageMemoryHit(
        context_id=_CONTEXT_ID,
        path="work/projects/perdura/okf-gaps",
        title="Prior guidance",
        excerpt="retry after a timeout",
        score=0.75,
        tags=("okf", "memory"),
    )

    dumped = hit.model_dump(mode="json")

    assert set(dumped) == {
        "context_id",
        "path",
        "title",
        "excerpt",
        "score",
        "tags",
        "markers",
    }
    assert dumped["context_id"] == str(_CONTEXT_ID)
    assert dumped["path"] == "work/projects/perdura/okf-gaps"
    assert dumped["tags"] == ["okf", "memory"]
    assert dumped["markers"] == []
    with pytest.raises(ValidationError):
        AgentVisibleMessageMemoryHit.model_validate(
            {
                "record_id": "work/projects/perdura/okf-gaps",
                "title": "Prior guidance",
                "excerpt": "retry after a timeout",
                "score": 0.75,
            }
        )


def test_memory_hit_markers_round_trip_and_a_recorded_hit_without_them_still_decodes() -> (
    None
):
    marked = AgentVisibleMessageMemoryHit(
        context_id=_CONTEXT_ID,
        path="notes/old-window",
        title="Old window",
        excerpt="releases run on Tuesdays",
        score=0.75,
        markers=("stale since 2026-01-01",),
    )
    recorded_before_markers = {
        "context_id": str(_CONTEXT_ID),
        "path": "notes/plain",
        "title": "Plain",
        "excerpt": "nothing to flag",
        "score": 0.5,
        "tags": [],
    }

    assert AgentVisibleMessageMemoryHit.model_validate(
        marked.model_dump(mode="json")
    ) == (marked)
    assert (
        AgentVisibleMessageMemoryHit.model_validate(recorded_before_markers).markers
        == ()
    )


def test_visible_message_attaches_memory_hits_alongside_guide() -> None:
    message = _message("message-1")
    hit = AgentVisibleMessageMemoryHit(
        context_id=_CONTEXT_ID,
        path="work/projects/perdura/okf-gaps",
        title="Prior guidance",
        excerpt="retry after a timeout",
        score=0.75,
        tags=("okf", "memory"),
    )

    visible = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=message.meta.id,
            name=message.meta.name,
            source=message.meta.source,
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=_Payload(text="visible"),
        guide=("read",),
        memory=(hit,),
    )

    assert visible.memory == (hit,)
    restored = AgentVisibleMessage.model_validate(visible.model_dump(mode="json"))
    assert restored == visible


def test_message_authority_is_closed_with_exactly_four_members() -> None:
    """MESSAGE-AUTHORITY-001: a closed, unique, four-member StrEnum."""

    assert issubclass(MessageAuthority, StrEnum)
    assert {member.value for member in MessageAuthority} == {
        "user",
        "external",
        "runtime",
        "agent",
    }
    assert MessageAuthority.USER == "user"
    assert MessageAuthority.EXTERNAL == "external"
    assert MessageAuthority.RUNTIME == "runtime"
    assert MessageAuthority.AGENT == "agent"


class _PayloadWithAuthorityKey(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    authority: str


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


class _EchoPresenter:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        return AgentVisibleMessageProjection(data=message.data)


@pytest.mark.parametrize(
    "audience",
    [
        OwnRunAudience(field="run_id"),
        OwnerContextAudience(field="context_id"),
        OperationOriginRunAudience(operation_field="operation_id"),
        DeliveryOriginRunAudience(delivery_field="delivery_id"),
        ChannelMemberAudience(channel_field="channel_id"),
        ContextBroadcastAudience(),
        NoRunAudience(reason="Only a person reads it."),
    ],
)
@pytest.mark.parametrize("lane", [FixedLane(), ProducingStepLane(step_field="step_id")])
def test_a_visibility_of_release_0_1_4_reads_back_as_it_was_stated(
    audience: MessageAudience, lane: LanePolicy
) -> None:
    stated = MessageVisibility(audience=audience, wake=WakeNever(), lane=lane)

    assert MessageVisibility.model_validate_json(stated.model_dump_json()) == stated
