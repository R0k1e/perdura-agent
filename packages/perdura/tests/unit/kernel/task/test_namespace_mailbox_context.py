"""Recovered Agent-visible `me` / mailbox context behavior.

The objects under test are the ones the sandbox actually installs under the
reserved name `me`: `StepRuntimeBinding`, its `MailboxTimeline`, and the
canonical `AgentVisibleMessage` values the timeline carries.
"""

from __future__ import annotations

import builtins
import dataclasses
import operator
from pathlib import Path
from typing import Protocol, runtime_checkable

import pytest
from helpers.python_values import encoded_python_value, python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.long_text import LongTextMarker, LongTextMarkerBody
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMemoryHit,
    AgentVisibleMessageMeta,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.visible_handles import (
    ChannelHandle,
    ChannelReplyHandle,
    UserChannelHandle,
    UserChannelReplyHandle,
)
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import DurableCommunicationMessageProjection
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_state import (
    MailboxTimeline,
    RuntimeMailboxHandleType,
    RuntimeMailboxMessage,
    StepMailboxBodyBinding,
    StepMailboxSnapshotBinding,
    StepRuntimeBinding,
    StepRuntimeMailboxHandleBinding,
    StepRuntimePreparation,
)
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import ValidationError


@runtime_checkable
class _ReplyItem(RuntimeMailboxMessage, Protocol):
    pass


_CONTEXT_ID = ContextId("context-mailbox")
_RUN_ID = RunId("run-mailbox")

_MESSAGE_NAME = MessageName("communication.message_posted")


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("actor:context:context-mailbox"),
    )


def _visible_message(
    message_id: str,
    *,
    at: float = 1.0,
    reply_to: str | None = None,
    caused_by: str | None = None,
) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=_MESSAGE_NAME,
            source=_source(),
            authority=MessageAuthority.RUNTIME,
            at=render_iso_timestamp(at, timezone_name=None),
            reply_to=MessageId(reply_to) if reply_to is not None else None,
            caused_by=MessageId(caused_by) if caused_by is not None else None,
        ),
        data=DurableCommunicationMessageProjection(
            content=TextMessageContent(
                kind=MessageContentKind.TEXT,
                text=message_id,
            ),
            attachments=(),
            parent_preview=None,
        ),
        guide=("Answer the user.",),
        memory=(
            AgentVisibleMessageMemoryHit(
                context_id=_CONTEXT_ID,
                path="preferences/language",
                title="Language",
                excerpt="Chinese",
                score=0.8,
                tags=("preference",),
                markers=("current",),
            ),
        ),
    )


def _fact_message(message_id: str) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=MessageName("plugin.im.tool_result"),
            source=_source(),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"status": "waiting_for_scan"},
        guide=("Inspect the result.",),
    )


def _opening_brief_message(message_id: str) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=MessageName("task.opening_brief"),
            source=_source(),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"workdir": [], "skills": [], "mcp": []},
        guide=("This is the Task opening inventory.",),
    )


def _step_binding(
    workdir: Path,
    *,
    step: int,
    mailbox: tuple[AgentVisibleMessage, ...],
    historical_mailbox_snapshots: tuple[StepMailboxSnapshotBinding, ...] = (),
    user_channel_message_ids: tuple[str, ...] = (),
    bind_mailbox_handles: bool = True,
    mailbox_body_bindings: tuple[StepMailboxBodyBinding, ...] = (),
) -> StepRuntimeBinding:
    HANDLE_CLASS_REGISTRY.register_class(AgentHandle)
    HANDLE_CLASS_REGISTRY.register_class(ChannelHandle)
    HANDLE_CLASS_REGISTRY.register_class(UserChannelHandle)
    HANDLE_CLASS_REGISTRY.register_class(PackagesHandle)
    HANDLE_CLASS_REGISTRY.register_class(ChannelReplyHandle)
    HANDLE_CLASS_REGISTRY.register_class(UserChannelReplyHandle)
    native = runtime_context(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=StepId(f"step-mailbox-{step}"),
        step_index=step,
    ).decode()
    namespace = TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir=str(workdir),
            context_id=native.context_id,
            run_id=native.run_id,
            runtime_identity=str(native.run_id),
        ),
        kernel_ns={"__builtins__": builtins},
    )
    return namespace.prepare_step_runtime(
        StepRuntimePreparation(
            context_id=native.context_id,
            run_id=native.run_id,
            step_id=native.step_id,
            endpoint_id=native.endpoint_id,
            step=StepSeq(step),
            user_root=workdir,
            workdir=workdir,
            shared=workdir.parent / "shared",
            started_at=native.started_at,
            arguments=encoded_python_value({}),
            return_contract=None,
            context=native.context,
            mailbox=mailbox,
            mailbox_handle_bindings=(
                tuple(
                    StepRuntimeMailboxHandleBinding(
                        step=StepSeq(binding_step),
                        message_id=message.meta.message_id,
                        handle_type=(
                            RuntimeMailboxHandleType.USER_CHANNEL_REPLY
                            if str(message.meta.message_id) in user_channel_message_ids
                            else RuntimeMailboxHandleType.CHANNEL_REPLY
                        ),
                        channel_id=ChannelId("channel-mailbox"),
                        owner_context_id=native.context_id,
                        reply_to_message_id=message.meta.message_id,
                    )
                    for binding_step, binding_mailbox in (
                        *((step, mailbox),),
                        *(
                            (snapshot.step, snapshot.mailbox)
                            for snapshot in historical_mailbox_snapshots
                        ),
                    )
                    for message in binding_mailbox
                    if message.meta.name == _MESSAGE_NAME
                )
                if bind_mailbox_handles
                else ()
            ),
            historical_mailbox_snapshots=historical_mailbox_snapshots,
            mailbox_body_bindings=mailbox_body_bindings,
            dashboard=native.dashboard,
        )
    )


def test_mailbox_message_preserves_required_structured_fields() -> None:
    message = _visible_message("message-1", at=12.5)

    assert message.meta.message_id == MessageId("message-1")
    assert message.meta.name == _MESSAGE_NAME
    assert message.meta.source == _source()
    assert message.meta.authority == MessageAuthority.RUNTIME
    assert message.meta.at == "1970-01-01T00:00:12+00:00"

    with pytest.raises(ValidationError):
        AgentVisibleMessage(
            **{
                "meta": AgentVisibleMessageMeta(
                    **{
                        "name": _MESSAGE_NAME,
                        "source": _source(),
                        "authority": MessageAuthority.RUNTIME,
                        "at": "1970-01-01T00:00:01+00:00",
                    }
                ),
            }
        )


def test_mailbox_message_preserves_reply_references() -> None:
    message = _visible_message(
        "message-2",
        reply_to="message-1",
        caused_by="message-0",
    )

    assert message.meta.reply_to == MessageId("message-1")
    assert message.meta.caused_by == MessageId("message-0")
    assert _visible_message("message-3").meta.reply_to is None


def test_mailbox_message_is_immutable() -> None:
    message = _visible_message("message-1")

    with pytest.raises(ValidationError):
        message.meta.__setattr__("at", "1970-01-01T00:00:02+00:00")
    with pytest.raises(ValidationError):
        message.meta.__setattr__("reply_to", MessageId("message-9"))


def test_mailbox_snapshot_is_immutable(tmp_path: Path) -> None:
    first = _visible_message("message-1")
    binding = _step_binding(tmp_path, step=0, mailbox=(first,))

    with pytest.raises(dataclasses.FrozenInstanceError):
        binding.mailbox.__setattr__("current_step", StepSeq(9))
    with pytest.raises(TypeError):
        operator.setitem(binding.mailbox[0], 0, _visible_message("message-2"))

    assert binding.mailbox[binding.step][0].meta == first.meta.model_dump(mode="json")
    assert binding.mailbox[binding.step][0].gist == first.data
    assert binding.mailbox[binding.step][0].guide == first.guide


def test_current_context_signature_has_its_native_identity(
    tmp_path: Path,
) -> None:
    binding = _step_binding(tmp_path, step=0, mailbox=())

    assert binding.context.context_id == _CONTEXT_ID
    assert binding.started_at == "1970-01-01T00:00:01+00:00"
    assert binding.context.args == {}
    assert binding.context.returns is None
    assert isinstance(binding.context, AgentHandle)
    assert binding.context.context_id == _CONTEXT_ID
    with pytest.raises(AttributeError):
        _ = binding.task_id


def test_mailbox_item_meta_and_gist_read_through_the_same_access_form(
    tmp_path: Path,
) -> None:
    """A delivered mailbox item exposes meta as a dict and gist as the body.

    Production evidence: an Agent used ``item.data["content"]`` and
    ``item.meta["message_id"]`` in the same code block; the second call raised
    ``TypeError: 'AgentVisibleMessageMeta' object is not subscriptable``
    because meta was an attribute-only frozen model while data was already a
    subscriptable dict. Meta stays dict access; the body is ``item.gist``.
    """

    message = _visible_message("message-1")
    binding = _step_binding(tmp_path, step=0, mailbox=(message,))
    item = binding.mailbox[binding.step][0]

    assert item.meta["message_id"] == str(message.meta.message_id)
    assert item.meta["authority"] == MessageAuthority.RUNTIME.value
    assert isinstance(item.gist, dict)
    content = item.gist["content"]
    assert isinstance(content, dict)
    assert content["text"] == "message-1"
    assert isinstance(item.meta, dict)
    assert isinstance(item.gist, dict)
    assert item.tool is None
    assert item.error is None
    assert item.memory == message.memory
    with pytest.raises(AttributeError):
        _ = item.data


def test_tool_result_mailbox_item_exposes_inner_gist_and_siblings(
    tmp_path: Path,
) -> None:
    message = AgentVisibleMessage(
        meta=_fact_message("tool-1").meta,
        data={
            "tool": "web.request",
            "gist": {"status": "ok", "body": "short"},
            "error": None,
        },
    )
    binding = _step_binding(tmp_path, step=0, mailbox=(message,))
    item = binding.mailbox[binding.step][0]

    assert item.gist == {"status": "ok", "body": "short"}
    assert item.tool == "web.request"
    assert item.error is None
    with pytest.raises(AttributeError):
        _ = item.data

    failure = AgentVisibleMessage(
        meta=_fact_message("tool-failure").meta,
        data={
            "tool": "web.request",
            "gist": {"status": "failed"},
            "error": "request refused",
        },
    )
    failed_binding = _step_binding(tmp_path, step=1, mailbox=(failure,))
    failed_item = failed_binding.mailbox[1][0]
    assert failed_item.gist == {"status": "failed"}
    assert failed_item.tool == "web.request"
    assert failed_item.error == "request refused"


def test_current_mailbox_snapshot_is_a_tuple(tmp_path: Path) -> None:
    only = _visible_message("message-1")
    binding = _step_binding(tmp_path, step=4, mailbox=(only,))

    current = binding.mailbox[binding.step]

    assert isinstance(current, tuple)
    assert current[0].meta == only.meta.model_dump(mode="json")


def test_fact_mailbox_item_exposes_no_reply_capability(tmp_path: Path) -> None:
    binding = _step_binding(tmp_path, step=0, mailbox=(_fact_message("fact-1"),))

    item = binding.mailbox[binding.step][0]

    assert not hasattr(item, "handle")
    assert not hasattr(item, "send")
    assert not hasattr(item, "messages")
    assert not hasattr(item, "request_input")


def test_opening_brief_mailbox_item_exposes_no_reply_capability(
    tmp_path: Path,
) -> None:
    binding = _step_binding(
        tmp_path,
        step=0,
        mailbox=(_opening_brief_message("brief-1"),),
    )

    item = binding.mailbox[binding.step][0]

    assert item.meta["name"] == "task.opening_brief"
    assert item.meta["authority"] == MessageAuthority.RUNTIME.value
    assert not hasattr(item, "reply")
    assert not hasattr(item, "messages")
    assert not hasattr(item, "thread")


def test_context_message_exposes_channel_reply_handle_only(tmp_path: Path) -> None:
    binding = _step_binding(
        tmp_path,
        step=0,
        mailbox=(_visible_message("context-message"),),
    )

    item = binding.mailbox[binding.step][0]

    assert isinstance(item, _ReplyItem)
    assert type(item.handle) is ChannelReplyHandle
    assert not hasattr(item, "send")
    assert hasattr(item, "messages")
    assert not hasattr(item.handle, "request_input")
    assert hasattr(item.handle, "reply")
    assert hasattr(item, "reply")
    assert not hasattr(item.handle, "send")


def test_context_message_direct_reply_and_messages_access_are_directed(
    tmp_path: Path,
) -> None:
    binding = _step_binding(
        tmp_path,
        step=0,
        mailbox=(_visible_message("context-message"),),
    )

    item = binding.mailbox[binding.step][0]

    assert isinstance(item, _ReplyItem)
    assert isinstance(item.handle, ChannelReplyHandle)

    # HandleTool descriptors bind a new wrapper on each access, so identity
    # is not stable. The contract is that the item forwards the Handle.
    assert callable(item.reply)
    assert callable(item.messages)
    assert item.reply.__qualname__ == item.handle.reply.__qualname__
    assert item.messages.__qualname__ == item.handle.messages.__qualname__
    with pytest.raises(
        AttributeError, match="no attribute 'unknown_mailbox_attribute'"
    ):
        _ = item.unknown_mailbox_attribute

    assert item.handle.reply_to_message_id == "context-message"
    assert item.handle.channel_id == "channel-mailbox"
    assert item.handle.owner_context_id == _CONTEXT_ID


def test_dashboard_message_exposes_user_channel_reply_handle(tmp_path: Path) -> None:
    binding = _step_binding(
        tmp_path,
        step=0,
        mailbox=(
            _visible_message(
                "dashboard-message",
            ),
        ),
        user_channel_message_ids=("dashboard-message",),
    )

    item = binding.mailbox[binding.step][0]

    assert isinstance(item, _ReplyItem)
    assert type(item.handle) is UserChannelReplyHandle
    assert not hasattr(item, "send")
    assert hasattr(item, "request_input")
    assert hasattr(item.handle, "reply")
    assert hasattr(item, "reply")
    assert not hasattr(item.handle, "send")
    assert hasattr(item.handle, "request_input")


def test_dashboard_is_the_context_owned_user_channel(tmp_path: Path) -> None:
    binding = _step_binding(tmp_path, step=0, mailbox=())

    dashboard = binding.dashboard

    assert type(dashboard) is UserChannelHandle
    assert dashboard.channel_id == "dashboard-1"
    assert dashboard.owner_context_id == _CONTEXT_ID
    assert callable(dashboard.send)


def test_im_message_exposes_user_channel_reply_handle(tmp_path: Path) -> None:
    binding = _step_binding(
        tmp_path,
        step=0,
        mailbox=(
            _visible_message(
                "im-message",
            ),
        ),
        user_channel_message_ids=("im-message",),
    )

    item = binding.mailbox[binding.step][0]

    assert isinstance(item, _ReplyItem)
    assert type(item.handle) is UserChannelReplyHandle
    assert item.handle.channel_id == "channel-mailbox"
    assert item.handle.reply_to_message_id == "im-message"


_FACT_ITEM_SURFACE = frozenset(
    {"visible", "full_text", "meta", "gist", "tool", "error", "guide", "memory"}
)
_MESSAGE_ITEM_SURFACE = _FACT_ITEM_SURFACE | {"handle", "reply", "messages", "thread"}
_USER_MESSAGE_ITEM_SURFACE = _MESSAGE_ITEM_SURFACE | {
    "request_approval",
    "request_confirmation",
    "request_input",
    "request_secret",
    "request_choice",
    "request_choices",
}


def _public_surface(item: object) -> frozenset[str]:
    return frozenset(name for name in dir(item) if not name.startswith("_"))


def test_each_mailbox_item_kind_has_one_declared_surface(tmp_path: Path) -> None:
    binding = _step_binding(
        tmp_path,
        step=0,
        mailbox=(
            _fact_message("fact-1"),
            _visible_message("context-message"),
            _visible_message(
                "dashboard-message",
            ),
        ),
        user_channel_message_ids=("dashboard-message",),
    )

    fact, task_message, user_message = binding.mailbox[binding.step]

    assert _public_surface(fact) == _FACT_ITEM_SURFACE
    assert _public_surface(task_message) == _MESSAGE_ITEM_SURFACE
    assert _public_surface(user_message) == _USER_MESSAGE_ITEM_SURFACE


def test_a_reply_handle_attribute_the_item_does_not_declare_is_not_reachable(
    tmp_path: Path,
) -> None:
    binding = _step_binding(
        tmp_path,
        step=0,
        mailbox=(
            _visible_message(
                "dashboard-message",
            ),
        ),
        user_channel_message_ids=("dashboard-message",),
    )

    item = binding.mailbox[binding.step][0]

    with pytest.raises(AttributeError):
        _ = item.channel_id


def test_communication_message_requires_private_canonical_binding(
    tmp_path: Path,
) -> None:
    with pytest.raises(
        ValueError,
    ):
        invalid_projection = AgentVisibleMessage(
            meta=AgentVisibleMessageMeta(
                message_id=MessageId("invalid-sender"),
                name=_MESSAGE_NAME,
                source=_source(),
                authority=MessageAuthority.RUNTIME,
                at="1970-01-01T00:00:01+00:00",
            ),
            data={
                "content": {"kind": "text", "text": "invalid-sender"},
                "attachments": [],
                "parent_preview": None,
            },
            guide=("Answer the user.",),
        )
        _step_binding(
            tmp_path,
            step=0,
            mailbox=(invalid_projection,),
            bind_mailbox_handles=False,
        )


def test_mailbox_timeline_returns_the_requested_historical_slice(
    tmp_path: Path,
) -> None:
    at_step_zero = _visible_message("message-0", at=1.0)
    at_step_two = _visible_message("message-2", at=3.0)
    binding = _step_binding(
        tmp_path,
        step=2,
        mailbox=(at_step_two,),
        historical_mailbox_snapshots=(
            StepMailboxSnapshotBinding(step=StepSeq(0), mailbox=(at_step_zero,)),
            StepMailboxSnapshotBinding(step=StepSeq(1), mailbox=()),
        ),
    )
    timeline = binding.mailbox

    assert timeline[0][0].meta == at_step_zero.meta.model_dump(mode="json")
    assert timeline[0][0].gist == at_step_zero.data
    assert timeline[1] == ()
    assert timeline[2][0].meta == at_step_two.meta.model_dump(mode="json")
    assert timeline[2][0].gist == at_step_two.data
    with pytest.raises(KeyError, match="Step is in the future"):
        timeline[3]


def test_a_future_mailbox_read_states_that_the_step_cannot_start_inside_this_block() -> (
    None
):
    timeline = MailboxTimeline(
        current_step=StepSeq(10),
        snapshots={StepSeq(10): ()},
    )

    with pytest.raises(KeyError) as next_step:
        timeline[11]
    with pytest.raises(KeyError) as far_step:
        timeline[15]

    assert next_step.value.args[0].startswith(
        "MailboxTimeline.__getitem__: Step is in the future; requested=11 current=10"
    )
    assert far_step.value.args[0].startswith(
        "MailboxTimeline.__getitem__: Step is in the future; requested=15 current=10"
    )


def test_runtime_preparation_binds_recorded_historical_mailbox_slices(
    tmp_path: Path,
) -> None:
    historical = _visible_message("message-0", at=1.0)
    current = _visible_message("message-2", at=3.0)

    binding = _step_binding(
        tmp_path,
        step=2,
        mailbox=(current,),
        historical_mailbox_snapshots=(
            StepMailboxSnapshotBinding(
                step=StepSeq(0),
                mailbox=(historical,),
            ),
            StepMailboxSnapshotBinding(
                step=StepSeq(1),
                mailbox=(),
            ),
        ),
    )

    assert binding.mailbox[0][0].meta == historical.meta.model_dump(mode="json")
    assert binding.mailbox[1] == ()
    assert binding.mailbox[2][0].meta == current.meta.model_dump(mode="json")


def test_a_prior_step_mailbox_item_is_addressable_by_its_own_step_index(
    tmp_path: Path,
) -> None:
    """An earlier Step's mailbox item stays reachable from a later Step.

    Scenario: a Run whose earlier Step (0) received a message; a later Step
    (1) addresses that earlier Step's mailbox by index; the earlier item is
    returned unchanged.
    """

    earlier = _visible_message("message-0", at=1.0)
    later = _visible_message("message-1", at=2.0)

    binding = _step_binding(
        tmp_path,
        step=1,
        mailbox=(later,),
        historical_mailbox_snapshots=(
            StepMailboxSnapshotBinding(step=StepSeq(0), mailbox=(earlier,)),
        ),
    )

    earlier_item = binding.mailbox[0][0]
    assert earlier_item.meta == earlier.meta.model_dump(mode="json")
    assert earlier_item.gist == earlier.data
    assert earlier_item.guide == earlier.guide


def test_mailbox_gist_can_reach_a_retained_stdout_body_without_a_new_method(
    tmp_path: Path,
) -> None:
    report = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId("report-0"),
            name=MessageName("step.report"),
            source=_source(),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={
            "step_index": 0,
            "text": LongTextMarker(
                long_text=LongTextMarkerBody(
                    ref=python_value_ref("stdout-body"),
                    total_characters=len("full stdout body"),
                    display="bounded",
                )
            ).model_dump(mode="json"),
        },
    )
    binding = _step_binding(
        tmp_path,
        step=1,
        mailbox=(),
        historical_mailbox_snapshots=(
            StepMailboxSnapshotBinding(step=StepSeq(0), mailbox=(report,)),
        ),
        mailbox_body_bindings=(
            StepMailboxBodyBinding(
                step=StepSeq(0),
                message_id=MessageId("report-0"),
                text="full stdout body",
            ),
        ),
    )

    gist = binding.mailbox[0][0].gist
    assert isinstance(gist, dict)
    assert gist["text"] == "full stdout body"
    assert report.data["text"] == LongTextMarker(
        long_text=LongTextMarkerBody(
            ref=python_value_ref("stdout-body"),
            total_characters=len("full stdout body"),
            display="bounded",
        )
    ).model_dump(mode="json")


def test_mailbox_snapshot_preserves_message_order(tmp_path: Path) -> None:
    first = _visible_message("message-1", at=1.0)
    second = _visible_message("message-2", at=2.0)
    third = _visible_message("message-3", at=3.0)

    binding = _step_binding(tmp_path, step=0, mailbox=(first, second, third))

    assert tuple(item.meta for item in binding.mailbox[binding.step]) == (
        first.meta.model_dump(mode="json"),
        second.meta.model_dump(mode="json"),
        third.meta.model_dump(mode="json"),
    )


def test_mailbox_timeline_is_not_an_eagerly_sized_sequence(tmp_path: Path) -> None:
    binding = _step_binding(tmp_path, step=0, mailbox=(_visible_message("message-1"),))

    with pytest.raises(TypeError):
        len(binding.mailbox)
