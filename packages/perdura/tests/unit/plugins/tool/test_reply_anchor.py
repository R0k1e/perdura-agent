from __future__ import annotations

import builtins

import pytest
from helpers.python_values import encoded_python_value
from helpers.runtime_context import runtime_context
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    EndpointMessageSource,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
    MailboxItemKind,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.reply_anchor import reply_anchor_message_id
from perdura.abi.tool.visible_handles import (
    ChannelHandle,
    ChannelReplyHandle,
    UserChannelHandle,
    UserChannelReplyHandle,
)
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_state import StepRuntimePreparation
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)


def _visible_message(
    message_id: str, *, name: str, authority: MessageAuthority
) -> AgentVisibleMessage:
    source = (
        RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("runtime"),
        )
        if authority is MessageAuthority.RUNTIME
        else EndpointMessageSource(
            kind=MessageSourceKind.ENDPOINT,
            endpoint_id=context_endpoint_id("user"),
        )
    )
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=parse_message_name(name),
            source=source,
            authority=authority,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={},
    )


def _mailbox_meta(
    message_id: str, *, name: str, authority: MessageAuthority
) -> JsonObject:
    """Build the JSON-object meta shape a real runtime mailbox item exposes.

    `_RuntimeMailboxItem.meta` (bootstrap.py) returns
    `AgentVisibleMessageMeta.model_dump(mode="json")`, so a stub covering
    `reply_anchor_message_id` must proxy that same dict form rather than the
    frozen model, matching real runtime behavior.
    """

    return _visible_message(message_id, name=name, authority=authority).meta.model_dump(
        mode="json"
    )


class _RuntimeMailboxItemStub:
    """A mailbox wrapper that proxies .meta, like me.mailbox[step][index]."""

    def __init__(self, meta: JsonObject) -> None:
        self._meta = meta

    @property
    def meta(self) -> JsonObject:
        return self._meta


@pytest.mark.parametrize(
    "authority",
    [MessageAuthority.USER, MessageAuthority.AGENT, MessageAuthority.EXTERNAL],
)
def test_a_channel_message_resolves_as_reply_to_anchor(
    authority: MessageAuthority,
) -> None:
    item = _RuntimeMailboxItemStub(
        _mailbox_meta(
            "mailbox-99", name="communication.message_posted", authority=authority
        )
    )
    assert reply_anchor_message_id(item) == "mailbox-99"


def test_a_runtime_record_is_refused_as_reply_to_naming_the_record() -> None:
    item = _RuntimeMailboxItemStub(
        _mailbox_meta(
            "mailbox-99",
            name="task.opening_brief",
            authority=MessageAuthority.RUNTIME,
        )
    )
    with pytest.raises(ValueError) as refusal:
        reply_anchor_message_id(item)
    assert "task.opening_brief" in str(refusal.value)
    assert MailboxItemKind.RECORD.value in str(refusal.value)


def test_a_runtime_record_refuses_every_reply_capability_member_naming_itself(
    tmp_path,
) -> None:
    record = mailbox_record(
        tmp_path,
        visible=_visible_message(
            "mailbox-1",
            name="task.opening_brief",
            authority=MessageAuthority.RUNTIME,
        ),
    )
    for member in (
        "reply",
        "messages",
        "thread",
        "request_approval",
        "request_confirmation",
        "request_input",
        "request_secret",
        "request_choice",
        "request_choices",
    ):
        assert not hasattr(record, member)
        with pytest.raises(AttributeError) as refusal:
            getattr(record, member)
        assert "task.opening_brief" in str(refusal.value)
        assert MailboxItemKind.RECORD.value in str(refusal.value)


def test_a_member_outside_reply_capability_is_an_ordinary_missing_attribute(
    tmp_path,
) -> None:
    record = mailbox_record(
        tmp_path,
        visible=_visible_message(
            "mailbox-1",
            name="task.opening_brief",
            authority=MessageAuthority.RUNTIME,
        ),
    )
    unrelated_member = "unrelated_member"
    assert not hasattr(record, unrelated_member)
    with pytest.raises(AttributeError):
        getattr(record, unrelated_member)


def mailbox_record(workdir, *, visible):
    """Read the record installed by the public Step namespace preparation."""
    for declaration in (
        UserChannelHandle,
        ChannelHandle,
        ChannelReplyHandle,
        UserChannelReplyHandle,
        AgentHandle,
        PackagesHandle,
    ):
        HANDLE_CLASS_REGISTRY.register_class(declaration)
    native = runtime_context(
        context_id=ContextId("mailbox-context"),
        run_id=RunId("mailbox-run"),
        step_id=StepId("mailbox-step"),
        step_index=0,
    ).decode()
    namespace = TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir=str(workdir),
            context_id=native.context_id,
            run_id=native.run_id,
            runtime_identity="mailbox-runtime",
        ),
        kernel_ns={"__builtins__": builtins},
    )
    bound = namespace.prepare_step_runtime(
        StepRuntimePreparation(
            context_id=native.context_id,
            run_id=native.run_id,
            step_id=native.step_id,
            endpoint_id=native.endpoint_id,
            step=StepSeq(0),
            user_root=workdir,
            workdir=workdir,
            shared=workdir / "shared",
            started_at=native.started_at,
            arguments=encoded_python_value({}),
            return_contract=None,
            context=native.context,
            mailbox=(visible,),
            dashboard=native.dashboard,
        )
    )
    return bound.mailbox[0][0]
