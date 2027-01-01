"""Historical opening messages retain their schema and reader projections."""

import pytest
from helpers.context_definitions import context_message_registry
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    RunOpeningBrief,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
)
from pydantic import ValidationError

_RUN = RunId("recorded-run")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("historical-opening"),
)


def _message(payload: RunOpeningBrief) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("recorded-opening"),
            name=RUN_OPENING_BRIEF,
            source=_SOURCE,
            at=OccurredAt(1),
        ),
        data=payload,
    )


def test_recorded_brief_requires_exactly_one_statement() -> None:
    definition = context_message_registry().resolve_current(RUN_OPENING_BRIEF)
    recorded = {
        "run_id": str(_RUN),
        "statements": [
            {
                "contributor_id": "declared-inputs",
                "statement": "Recorded.",
                "subjects": ["a"],
                "subjects_not_listed": 0,
            },
            {
                "contributor_id": "workdir",
                "statement": "Recorded.",
                "subjects": [],
                "subjects_not_listed": 0,
            },
        ],
    }
    with pytest.raises(ValidationError) as refused:
        definition.payload.model_validate(recorded)
    assert refused.value.errors()[0]["loc"] == ("statements",)
    assert refused.value.errors()[0]["type"] == "too_long"
    assert definition.scope is MessageScope.CONTEXT
