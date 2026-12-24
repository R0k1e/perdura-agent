from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.context import ContextTitleSource
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.metadata_commands import (
    ChangeContextMetadata,
    metadata_command_definitions,
    metadata_message_definitions,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

_CONTEXT_ID = ContextId("context-1")

_text = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",)),
    min_size=1,
    max_size=40,
).filter(lambda value: bool(value.strip()))
_goal_text = st.one_of(st.just(""), _text)


def _state(title: str, goal: str) -> ContextState:
    return ContextState(
        record=ContextRecord(
            context_id=_CONTEXT_ID,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title=title,
            instructions=goal,
            opened_message_id=MessageId("context-opened"),
            provisioning_message_id=MessageId("context-provisioned"),
        ),
    )


@given(
    initial_title=_text,
    initial_goal=_goal_text,
    next_title=_text,
)
def test_metadata_change_updates_title_and_preserves_the_creation_goal(
    initial_title: str,
    initial_goal: str,
    next_title: str,
) -> None:
    opened_state = _state(initial_title, initial_goal)
    request = ChangeContextMetadata(
        context_id=_CONTEXT_ID,
        expected_revision=0,
        title=next_title,
        message_id=MessageId("metadata-changed"),
        occurred_at=OccurredAt(2.0),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test.context-metadata"),
        ),
    )
    messages = metadata_command_definitions()[0].decision(request, opened_state)
    message = messages[0]
    reducer = metadata_message_definitions()[0].reducer

    changed_state = reducer(opened_state, message)

    assert isinstance(changed_state, ContextState)
    assert changed_state.record == opened_state.record.model_copy(
        update={
            "title": next_title.strip(),
            "title_source": ContextTitleSource.MANUAL,
            "revision": 1,
        }
    )
    assert changed_state.record.context_id == _CONTEXT_ID
    assert changed_state.record.opened_message_id == MessageId("context-opened")
    assert changed_state.record.provisioning_message_id == MessageId(
        "context-provisioned"
    )
