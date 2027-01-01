"""A presentation states its visibility, and a Context change is no input."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessagePresentation,
    MessagePresentationRegistration,
)
from perdura.kernel.context.change import (
    derive_context_changed_message_id,
)
from perdura.kernel.context.rows import INPUT
from perdura.kernel.context.work.commands import CANCEL_WORK, CREATE_WORK
from perdura.kernel.context.work.models import CancelWorkItem, CreateWorkItem
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkCancellationReason
from perdura.primitive.identities import MessageId, OccurredAt, WorkItemId
from pydantic import BaseModel, ConfigDict, ValidationError

_UNDECLARED_NAME = parse_message_name("test.control_plane_fact_with_no_audience")


class _UndeclaredFact(BaseModel):
    """A closed, frozen payload standing in for a forgotten control-plane kind."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    note: str


class _UndeclaredPresentation:
    """A presentation that would admit the Message if eligibility let it through."""

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection | None:
        del message, context
        return AgentVisibleMessageProjection(data={"note": "should never be seen"})


def test_a_registration_cannot_be_built_without_a_visibility_declaration() -> None:
    with pytest.raises(ValidationError) as failure:
        MessagePresentationRegistration(  # ty: ignore[missing-argument]
            target=_UNDECLARED_NAME,
            presentation=MessagePresentation(projector=_UndeclaredPresentation()),
        )

    missing_fields = {
        error["loc"][0]
        for error in failure.value.errors()
        if error["type"] == "missing"
    }
    assert missing_fields == {"visibility"}


async def test_a_context_change_is_no_input_of_its_context(tmp_path: Path) -> None:
    """A change to a WorkItem is told where it is shown, not as an input."""

    context = await open_lived_context(tmp_path / "domain.db")
    await context.happens(
        CREATE_WORK,
        CreateWorkItem(
            work_item_id=WorkItemId("item"),
            context_id=context.store.context_id,
            goal="do the thing",
            initial_refs=(MessageId("instruction"),),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("created"),
            occurred_at=OccurredAt(context.time),
        ),
    )
    await context.happens(
        CANCEL_WORK,
        CancelWorkItem(
            work_item_id=WorkItemId("item"),
            reason=WorkCancellationReason.REQUESTED,
            message_id=MessageId("cancelled"),
            occurred_at=OccurredAt(context.time),
        ),
    )

    changed = derive_context_changed_message_id(MessageId("cancelled"))
    assert await context.store.log.get(changed) is not None
    assert await context.read(lambda rows: rows.all(INPUT)) == ()
    await context.close()
