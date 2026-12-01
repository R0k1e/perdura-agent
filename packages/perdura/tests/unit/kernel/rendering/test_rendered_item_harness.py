"""Smoke test: the rendered-item harness against one real production message.

Proves `support.rendered_item.render_one_item` produces the same shape of
text the real Step-prompt pipeline produces, using the real
`PluginToolResultPresentation` and no stand-in projector.
"""

from __future__ import annotations

from datetime import UTC, datetime

from perdura.abi.execution.syscall import (
    SyscallResult,
)
from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.tool_result import (
    PLUGIN_TOOL_RESULT_VISIBILITY,
    PluginToolResultPayload,
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RuntimeComponentId,
)
from support.rendered_item import render_one_item


def _context() -> AgentViewContext:
    return AgentViewContext(
        bounded_parent_previews=(),
        media_budget=None,
        timezone_policy=TimezonePolicy(),
        tool_docs_snapshot=None,
        endpoint_authorities=(),
        viewer_endpoint_id=None,
        requester_endpoint_id=None,
        work_item_goals=(),
    )


def test_a_successful_tool_result_renders_through_the_real_pipeline() -> None:
    """MBX-004/MBX-014 (agent_projections.toml scenario
    ``a_tool_result_projects_the_call_and_its_value``): a ``work.create``
    call returning a ``WorkItemHandle`` renders as ``{tool, returned}``,
    with the Handle projected to its type and declared state -- never its
    ``operation_id``, and never the raw identity model (its ``work_item_id``,
    the ``_is_handle`` marker, or the ``handle_type``/``type`` duplication the
    persisted payload carries).

    ``result.value`` here is the real shape
    ``BaseHandle.tool_result_data()``/``WorkItemHandle.tool_result_data()``
    produce (``kernel/task/public_value_projection.py:project_agent_json``):
    a dict marked ``_is_handle=True`` carrying the Handle's identity field
    (``work_item_id``), its ``handle_type``, and ``handle_states`` (the same
    reference/session/result vocabulary ``[Handles]`` reads) -- not a
    hand-simplified stand-in.
    """

    name = PluginName("tool-task")
    definition = build_plugin_tool_result_definition(name, scope=MessageScope.CONTEXT)
    presentation = build_plugin_tool_result_presentation(name)
    payload = PluginToolResultPayload(
        operation_id=OperationId("op-1"),
        tool_name="work.create",
        result=SyscallResult(
            value={
                "type": "WorkItemHandle",
                "_is_handle": True,
                "work_item_id": "wi-1",
                "handle_type": "WorkItemHandle",
                "handle_states": {"reference": "present"},
                "operation": "work",
            }
        ),
    )
    message = Message(
        meta=MessageMeta(
            id=MessageId("msg-1"),
            name=definition.name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:run"),
            ),
            at=OccurredAt(1.0),
        ),
        data=payload,
    )
    text = render_one_item(
        definition=definition,
        presentation=presentation,
        visibility=PLUGIN_TOOL_RESULT_VISIBILITY,
        message=message,
        context=_context(),
    )
    assert "me.mailbox[1][0]" in text
    # Agent-facing gist is the inner payload; tool is a sibling comment.
    # Nested Handle projection keys are sorted (`python_literal`).
    assert 'gist = {"reference": "present", "type": "WorkItemHandle"}' in text
    assert "# tool=work.create" in text


def test_the_at_line_states_local_wall_clock_time_with_no_redundant_offset() -> None:
    """HDR-001, through the real pipeline end to end.

    `message_transform_pipeline.py`'s `_visible_meta` performs the real
    UTC-to-``user_timezone`` conversion (`render_iso_timestamp`);
    `_render_meta_comment` then drops the now-redundant offset
    (`drop_explicit_utc_offset`). This proves both stages together against a
    known epoch and a non-UTC timezone, not just the isolated formatter.
    """

    name = PluginName("tool-task")
    definition = build_plugin_tool_result_definition(name, scope=MessageScope.CONTEXT)
    presentation = build_plugin_tool_result_presentation(name)
    payload = PluginToolResultPayload(
        operation_id=OperationId("op-1"),
        tool_name="work.create",
        result=SyscallResult(
            value={
                "type": "WorkItemHandle",
                "_is_handle": True,
                "work_item_id": "wi-1",
                "handle_type": "WorkItemHandle",
                "handle_states": {"reference": "present"},
                "operation": "work",
            }
        ),
    )
    # 2026-06-07T00:00:00Z is 2026-06-07T08:00:00 in Asia/Shanghai (UTC+8).
    epoch = datetime(2026, 6, 7, 0, 0, 0, tzinfo=UTC).timestamp()
    message = Message(
        meta=MessageMeta(
            id=MessageId("msg-3"),
            name=definition.name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:run"),
            ),
            at=OccurredAt(epoch),
        ),
        data=payload,
    )
    context = AgentViewContext(
        bounded_parent_previews=(),
        media_budget=None,
        timezone_policy=TimezonePolicy(user_timezone="Asia/Shanghai"),
        tool_docs_snapshot=None,
        endpoint_authorities=(),
        viewer_endpoint_id=None,
        requester_endpoint_id=None,
        work_item_goals=(),
    )
    text = render_one_item(
        definition=definition,
        presentation=presentation,
        visibility=PLUGIN_TOOL_RESULT_VISIBILITY,
        message=message,
        context=context,
    )
    assert "at=2026-06-07T08:00:00\n" in text
