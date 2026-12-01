from __future__ import annotations

import math

import pytest
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.primitive.identities import (
    CommandId,
    EndpointId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict, ValidationError


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    count: int


class _MutablePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str


class _OpenPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")

    text: str


def _meta() -> MessageMeta:
    return MessageMeta(
        id=MessageId("message-1"),
        name=parse_message_name("task.created"),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("job-actor"),
        ),
        at=OccurredAt(42.5),
    )


def test_message_is_a_closed_frozen_envelope_with_explicit_identity_and_time() -> None:
    message = Message(meta=_meta(), data=_Payload(text="hello", count=2))

    assert message.model_dump(mode="json") == {
        "meta": {
            "id": "message-1",
            "name": "task.created",
            "source": {
                "kind": "runtime",
                "component_id": "job-actor",
                "content_authority": "runtime",
            },
            "at": 42.5,
            "reply_to": None,
            "caused_by": None,
        },
        "data": {"text": "hello", "count": 2},
    }

    with pytest.raises(ValidationError, match="frozen_instance"):
        message.__setattr__("meta", _meta())

    with pytest.raises(ValidationError, match="extra_forbidden"):
        Message.model_validate(
            {"meta": _meta(), "data": _Payload(text="x", count=1), "seq": 1}
        )


def test_message_meta_has_no_implicit_uuid_or_clock_defaults() -> None:
    with pytest.raises(ValidationError) as error:
        MessageMeta.model_validate(
            {
                "name": "task.created",
                "source": {
                    "kind": "runtime",
                    "component_id": "job-actor",
                    "content_authority": "runtime",
                },
            }
        )

    missing_fields = {item["loc"] for item in error.value.errors()}
    assert ("id",) in missing_fields
    assert ("at",) in missing_fields


@pytest.mark.parametrize("invalid_time", [math.nan, math.inf, -math.inf, -0.01])
def test_message_rejects_non_replayable_occurrence_times(invalid_time: float) -> None:
    with pytest.raises(ValidationError):
        MessageMeta(
            id=MessageId("message-1"),
            name=parse_message_name("task.created"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("job-actor"),
            ),
            at=OccurredAt(invalid_time),
        )


def test_message_requires_a_validated_closed_frozen_payload_model() -> None:
    with pytest.raises(ValidationError):
        Message.model_validate({"meta": _meta(), "data": {"text": "raw"}})

    with pytest.raises(ValidationError, match="frozen"):
        Message(meta=_meta(), data=_MutablePayload(text="mutable"))

    with pytest.raises(ValidationError, match=r"extra.*forbid"):
        Message(meta=_meta(), data=_OpenPayload(text="open", additional="value"))


def test_message_source_is_a_closed_discriminated_union() -> None:
    with pytest.raises(ValidationError, match="union_tag_not_found"):
        MessageMeta.model_validate(
            {
                "id": "message-1",
                "name": "task.created",
                "source": {"component_id": "job-actor"},
                "at": 1.0,
            }
        )


def test_endpoint_message_source_uses_the_canonical_endpoint_parser() -> None:
    source = EndpointMessageSource(
        kind=MessageSourceKind.ENDPOINT,
        endpoint_id=context_endpoint_id("task-1"),
    )

    assert source.endpoint_id == context_endpoint_id("task-1")

    with pytest.raises(ValidationError, match="EndpointId"):
        EndpointMessageSource(
            kind=MessageSourceKind.ENDPOINT,
            endpoint_id=EndpointId("unknown:endpoint"),
        )

    with pytest.raises(ValidationError, match="EndpointId"):
        EndpointMessageSource(
            kind=MessageSourceKind.ENDPOINT,
            endpoint_id=EndpointId("im-session:feishu:main:chat-7"),
        )

    with pytest.raises(ValidationError, match="extra_forbidden"):
        MessageMeta.model_validate(
            {
                "id": "message-1",
                "name": "task.created",
                "source": {
                    "kind": "runtime",
                    "component_id": "job-actor",
                    "endpoint_id": "task:1",
                },
                "at": 1.0,
            }
        )


def test_opaque_command_and_message_identities_are_distinct_type_authorities() -> None:
    assert CommandId is not MessageId
    assert CommandId.__supertype__ is not MessageId
