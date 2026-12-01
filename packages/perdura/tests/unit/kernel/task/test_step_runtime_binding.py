from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import ValidationError
from support.rendered_item import prepare_mailbox_binding


def _visible(message_id: str) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=parse_message_name("runtime.visible"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:test"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={},
        guide=(),
    )


_CONTEXT_ID = ContextId("context-1")


def test_me_is_frozen_and_mailbox_uses_the_exact_current_message_tuple() -> None:
    visible = (_visible("message-1"), _visible("message-2"))
    binding = prepare_mailbox_binding(
        visible,
        context_id=_CONTEXT_ID,
        run_id=RunId("run-1"),
        step_id=StepId("step-3"),
        arguments={"input": 1},
    )
    messages = binding.mailbox[3]
    context = binding.context

    assert tuple(item.meta for item in messages) == tuple(
        item.meta.model_dump(mode="json") for item in visible
    )
    assert binding.mailbox[3] is messages
    assert binding.context.args == {"input": 1}
    assert binding.context.goal == "Do it"
    assert binding.goal == "Do it"
    assert isinstance(binding.goal, str)
    assert binding.started_at == "1970-01-01T00:00:09+00:00"
    with pytest.raises(ValidationError):
        context.__setattr__("context_id", ContextId("other-context"))
    assert binding.visible_message("context-opened") is binding.context
    assert binding.visible_message("message-1") is messages[0]
    assert binding.context.context_id == ContextId("context-1")
    assert binding.dashboard.owner_context_id == ContextId("context-1")
    assert isinstance(binding.workspace, Path)
    assert isinstance(binding.agentdir, Path)
    assert isinstance(binding.userdir, Path)
    with pytest.raises(AttributeError):
        _ = binding.workdir
    with pytest.raises(AttributeError):
        _ = binding.private
    with pytest.raises(AttributeError):
        _ = binding.shared
    with pytest.raises(FrozenInstanceError):
        binding.__setattr__("step", StepSeq(4))
    with pytest.raises(AttributeError):
        _ = binding.task_id
