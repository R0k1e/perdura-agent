"""Historical opening messages retain their schema and reader projections."""

from pathlib import Path

import pytest
from helpers.context_definitions import context_message_registry
from helpers.historical_step_commands import recorded_empty_opening
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.kernel.communication.models import resolve_message_source_authority
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    RunOpeningBrief,
    RunOpeningBriefPresentation,
    run_opening_brief_guide,
)
from perdura.kernel.execution.opening_statement import RunOpeningBriefStatement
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


def test_recorded_brief_retains_runtime_authority_and_workdir_projection() -> None:
    message = _message(recorded_empty_opening(_RUN))
    assert (
        resolve_message_source_authority(message.meta.source, ())
        is MessageAuthority.RUNTIME
    )
    projection = RunOpeningBriefPresentation()(message, AgentViewContext())
    assert projection.data["statements"][0]["contributor_id"] == "workdir"
    assert run_opening_brief_guide(message, AgentViewContext()) == ()


def test_recorded_skill_brief_retains_its_guide() -> None:
    message = _message(
        RunOpeningBrief(
            run_id=_RUN,
            statements=(
                RunOpeningBriefStatement(
                    contributor_id="skills",
                    statement="Available skills.",
                    subjects=("review",),
                ),
            ),
        )
    )
    guide = run_opening_brief_guide(message, AgentViewContext())
    assert len(guide) == 1
    assert "skill.activate" in guide[0]


def test_recorded_declared_inputs_project_to_confined_attachments() -> None:
    message = _message(
        RunOpeningBrief(
            run_id=_RUN,
            statements=(
                RunOpeningBriefStatement(
                    contributor_id="declared-inputs",
                    statement="Inputs.",
                    subjects=("res-a", "res-b"),
                ),
            ),
        )
    )
    projection = RunOpeningBriefPresentation()(message, AgentViewContext())
    attachments = projection.data["attachments"]
    assert isinstance(attachments, list)
    assert len(attachments) == 2
    for attachment in attachments:
        path = Path(attachment["path"])
        assert not path.is_absolute()
        assert path.parts[0] == "attachments"
    assert projection.data["statements"][0]["subjects"] == []
