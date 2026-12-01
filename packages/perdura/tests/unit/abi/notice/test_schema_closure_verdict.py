"""The schema closure verdict is a property of the type, decided once."""

from __future__ import annotations

from typing import Any

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
    require_closed_frozen_model_type,
)
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId
from pydantic import BaseModel, ConfigDict


class _Closed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


class _Mutable(BaseModel):
    model_config = ConfigDict(frozen=False, extra="forbid")

    value: int


class _Open(BaseModel):
    model_config = ConfigDict(frozen=True)

    value: int


class _OtherClosed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


def test_a_model_type_remains_accepted_across_repeated_checks() -> None:
    for _ in range(5):
        assert require_closed_frozen_model_type(_Closed, location="first") is _Closed


def test_repeated_message_construction_preserves_its_exact_payload() -> None:
    payload = _Closed(value=1)
    meta = MessageMeta(
        id=MessageId("m-1"),
        name="task.message_posted",
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:closure"),
        ),
        at=OccurredAt(1.0),
    )
    for _ in range(5):
        message = Message(meta=meta, data=payload)
        assert message.data is payload
        assert message.model_dump(mode="json")["data"] == {"value": 1}


@pytest.mark.parametrize("rejected", [_Mutable, _Open])
def test_a_rejected_type_raises_with_its_own_caller_location_every_time(
    rejected: type[BaseModel],
) -> None:
    for attempt in range(3):
        with pytest.raises(ValueError) as error:
            require_closed_frozen_model_type(rejected, location=f"caller-{attempt}")
        assert f"caller-{attempt}" in str(error.value)


def test_an_open_annotation_is_still_rejected_after_a_sibling_type_is_accepted() -> (
    None
):
    class _Nested(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")

        # Type-boundary rationale: this test asserts the closure check rejects Any.
        value: Any

    require_closed_frozen_model_type(_Closed, location="accepted-sibling")

    with pytest.raises(ValueError, match="rejects Any"):
        require_closed_frozen_model_type(_Nested, location="nested")


def test_typed_instance_guard_returns_the_existing_exact_instance() -> None:
    model = _Closed(value=1)

    result = require_closed_frozen_model_instance(
        model,
        model_type=_Closed,
        location="typed-instance",
    )

    if result is not model:
        raise AssertionError("typed instance guard did not preserve identity")


def test_typed_instance_guard_rejects_a_different_closed_model_type() -> None:
    with pytest.raises(ValueError, match="expected exact model type"):
        require_closed_frozen_model_instance(
            _OtherClosed(value=1),
            model_type=_Closed,
            location="typed-instance",
        )
