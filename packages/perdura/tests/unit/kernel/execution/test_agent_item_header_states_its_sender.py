"""The Mailbox header of an `agent` item states who sent it.

`agent` is the authority of a Context's own receipt and of every other Context's
message, so it alone does not say whose words an item holds. The header adds
`sender=`: `me.context` for the reader's own, otherwise its current binding or a readable source label.
Every other authority names one source and states no sender.
"""

from __future__ import annotations

import shlex

from helpers.runtime_context import runtime_context
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    EndpointMessageSource,
    MessageAuthority,
    MessageSource,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, im_session_endpoint_id
from perdura.abi.tool.handle_status import ReferenceState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.execution.agent_prompt_rendering import render_mailbox
from perdura.kernel.execution.runtime_context import StepParentBinding
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

_READER = ContextId("context-reader")
_OTHER = ContextId("context:other")


def _item(
    source: MessageSource,
    authority: MessageAuthority,
    *,
    sender_context_id: ContextId | None = None,
) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId("m-1"),
            name=parse_message_name("communication.message_posted"),
            source=source,
            authority=authority,
            sender_context_id=sender_context_id,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"content": {"kind": "text", "text": "hello"}},
    )


def _from(
    endpoint_id: EndpointId,
    authority: MessageAuthority,
    *,
    sender_context_id: ContextId | None = None,
) -> AgentVisibleMessage:
    return _item(
        EndpointMessageSource(kind=MessageSourceKind.ENDPOINT, endpoint_id=endpoint_id),
        authority,
        sender_context_id=sender_context_id,
    )


def _header_fields(
    message: AgentVisibleMessage,
    *,
    viewer_context_id: ContextId | None,
    namespace: AgentDataPlaneNamespaceObservation | None = None,
) -> dict[str, str]:
    context = AgentContext(
        definition=AgentDefinition(base_instructions=("Follow the context.",)),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=ContextId("context-1"), instructions="Goal"
            ),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(message,),
    )
    text = render_mailbox(
        context,
        step_index=StepSeq(0),
        viewer_context_id=viewer_context_id,
        namespace=namespace,
    ).text
    header = next(line for line in text.splitlines() if " name=" in line)
    kind, *fields = shlex.split(header.removeprefix("# "))
    return {"kind": kind, **dict(part.split("=", 1) for part in fields)}


def test_the_readers_own_message_is_headed_as_its_own() -> None:
    own = _from(
        context_endpoint_id(_READER), MessageAuthority.AGENT, sender_context_id=_READER
    )

    assert _header_fields(own, viewer_context_id=_READER)["sender"] == "me.context"


def test_another_contexts_message_is_headed_by_the_id_its_context_handle_carries() -> (
    None
):
    other = _from(
        context_endpoint_id(_OTHER), MessageAuthority.AGENT, sender_context_id=_OTHER
    )

    assert _header_fields(other, viewer_context_id=_READER)["sender"] == "another Agent"


def test_a_rendering_for_no_context_states_the_sending_contexts_id() -> None:
    own = _from(
        context_endpoint_id(_READER), MessageAuthority.AGENT, sender_context_id=_READER
    )

    assert _header_fields(own, viewer_context_id=None)["sender"] == "another Agent"


def test_an_authority_that_names_one_source_states_no_sender() -> None:
    from_user = _from(
        im_session_endpoint_id("dashboard", "default", "context-reader"),
        MessageAuthority.USER,
    )
    from_runtime = _item(
        RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("actor:context"),
        ),
        MessageAuthority.RUNTIME,
    )
    agent = _from(
        context_endpoint_id(_OTHER), MessageAuthority.AGENT, sender_context_id=_OTHER
    )

    stated = {
        message.meta.authority: sorted(
            _header_fields(message, viewer_context_id=_READER)
        )
        for message in (from_user, from_runtime, agent)
    }

    assert stated == {
        MessageAuthority.USER: ["at", "authority", "kind", "name"],
        MessageAuthority.RUNTIME: ["at", "authority", "kind", "name"],
        MessageAuthority.AGENT: ["at", "authority", "kind", "name", "sender"],
    }


def test_a_context_without_parent_records_its_existing_shape() -> None:
    """A root Context omits `parent`; a child records its Channel identity."""

    context_id = ContextId("context-child")
    recorded = runtime_context(
        context_id=context_id,
        run_id=RunId("run-child"),
        step_id=StepId("step-child"),
    )
    context = recorded.decode()
    with_parent = type(recorded).record(
        context.model_copy(
            update={
                "parent": StepParentBinding(
                    channel_id=ChannelId("channel:shared"),
                    owner_context_id=context_id,
                )
            }
        )
    )

    assert context.parent is None
    assert type(recorded).record(context).data == recorded.data
    assert with_parent.decode().parent == StepParentBinding(
        channel_id=ChannelId("channel:shared"),
        owner_context_id=context_id,
    )


def test_the_current_namespace_names_the_parent_without_an_extra_meta_field() -> None:
    observation = AgentDataPlaneNamespaceObservation(
        functions=(),
        variables=(),
        variable_memory_total_bytes=0,
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="me.parent",
                handle_type="ChannelHandle",
                lifecycle_kind=HandleLifecycleKind.LOGICAL_VIEW,
                state=HandleStateResult(
                    kind="ChannelHandle",
                    identity={
                        "channel_id": str(parent_context_channel_id(_READER, _OTHER))
                    },
                    reference=ReferenceState.PRESENT,
                    summary="present",
                ),
            ),
        ),
    )
    item = _from(
        context_endpoint_id(_OTHER), MessageAuthority.AGENT, sender_context_id=_OTHER
    )
    assert (
        _header_fields(item, viewer_context_id=_READER, namespace=observation)["sender"]
        == "me.parent"
    )
