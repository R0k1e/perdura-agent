"""The Mailbox view of a tool-result row.

A tool result's gist is the value the call returned, shown as that value:
no call name has a shape or a bound of its own
(the one bound itself is
exercised in `test_a_mailbox_item_folds_at_one_bound.py`). These tests exercise
the real public rendering boundary, `render_mailbox`, with hand-built
`AgentVisibleMessage` fixtures shaped like `PluginToolResultAgentView`'s
serialized `{tool, gist, error}` view -- the same shape
`PluginToolResultPresentation` produces -- and, where the recorded call name
matters, the real presentation pipeline.

`gist`'s own value is rendered as a Python literal with double-quoted strings
(`python_literal`), not JSON or `repr`'s default single quotes; assertions
below match that convention.
"""

from __future__ import annotations

from functools import cache

from helpers.agent_context import empty_agent_data_plane
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.json import JsonValue
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.plugin.tool_result import (
    PLUGIN_TOOL_RESULT_VISIBILITY,
    PluginToolResultPayload,
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.agent_prompt_namespace_rendering import python_literal
from perdura.kernel.execution.agent_prompt_rendering import render_mailbox
from perdura.plugins.builtin.shell.driver import (
    ShellInvocationObservation,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RuntimeComponentId,
    StepSeq,
)
from support.rendered_item import render_one_item

_TOOL_RESULT_NAME = parse_message_name("plugin.tool-fixture.tool_result")


def _tool_result(
    message_id: str, *, tool: str, gist: object, error: object = None
) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=_TOOL_RESULT_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:mailbox-tool-summaries"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"tool": tool, "gist": gist, "error": error},
    )


def _rendered(
    *messages: AgentVisibleMessage, padding: int = 0, step_index: int = 0
) -> str:
    """Render one Step's Mailbox, optionally padded with ordinary messages.

    ``padding`` adds plain messages, so a row is shown to render the same
    alone and in a crowded Step.
    """

    filler = tuple(
        _tool_result(f"filler-{index}", tool="web.request", gist=f"filler {index}")
        for index in range(padding)
    )
    context = AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",)
        ),
        data_plane=empty_agent_data_plane(),
        visible_messages=(*messages, *filler),
    )
    return render_mailbox(context, step_index=StepSeq(step_index)).text


def test_web_request_json_gist_renders_kind_and_the_api_object() -> None:
    message = _tool_result(
        "m-1",
        tool="web.request",
        gist={
            "kind": "json",
            "status_code": 200,
            "content_type": "application/json",
            "download_required": False,
            "json": {"value": "ok"},
            "text": None,
        },
    )
    rendered = _rendered(message, padding=40)

    assert '"kind": "json"' in rendered
    assert '"value": "ok"' in rendered


def test_mcp_call_result_gist_is_the_returned_value() -> None:
    """MCP-ROW-002: project whatever get() returned, not a shape description."""

    returned = [{"type": "text", "text": "ok"}]
    legacy = {
        "media_paths": ["me.taskdir/mcp/a.png"],
        "structured": {"n": 1},
        "text": "hello",
    }

    for value in (returned, legacy):
        rendered = _rendered(_tool_result("m-1", tool="MCPCallHandle.get", gist=value))
        assert f"gist = {python_literal(value)}" in rendered


def test_a_short_id_renders_verbatim_not_excerpted() -> None:
    """MBX-006's atomic-token branch: a short scalar is left exactly as-is."""

    message = _tool_result("m-1", tool="CodeHandle.get", gist="code-result-42")
    rendered = _rendered(message, padding=40)

    assert 'gist = "code-result-42"' in rendered


def test_im_qr_content_is_never_mid_url_truncated() -> None:
    url = "https://open.feishu.cn/authorize?token=" + "a" * 300
    message = _tool_result(
        "m-1",
        tool="comms.feishu.setup.begin",
        gist={"status": "waiting_for_scan", "artifacts": {"qr_content": url}},
    )
    rendered = _rendered(message, padding=40)

    assert url in rendered


def test_plugin_content_digest_is_never_mid_object_truncated() -> None:
    digest = "sha256:" + "f" * 64
    message = _tool_result(
        "m-1",
        tool="workspace.plugins.install",
        gist={
            "plugin_name": "acme",
            "content_digest": digest,
            "manifest_summary": "installed",
        },
    )
    rendered = _rendered(message, padding=40)

    assert digest in rendered


def test_empty_list_payload_renders_as_gist_list() -> None:
    message = _tool_result("m-1", tool="work.list", gist=[])
    rendered = _rendered(message)

    assert "gist = []" in rendered
    assert "# tool=work.list" in rendered


def test_the_rendered_label_is_gist_not_data() -> None:
    message = _tool_result("m-1", tool="web.request", gist={"status": "ok"})
    rendered = _rendered(message)

    assert "gist = " in rendered


def test_an_unaffected_kind_is_unchanged() -> None:
    """MBX-005/MBX-009: a kind not named in MBX-001/003/007 is unaffected."""

    message = _tool_result(
        "m-1", tool="web.request", gist={"status": "ok", "body": "short"}
    )
    rendered = _rendered(message)

    assert 'gist = {"body": "short", "status": "ok"}' in rendered
    assert "# tool=web.request" in rendered


def _gist_and_guide(rendered: str) -> tuple[str, list[str]]:
    """The row's gist line and the comment lines after its ``# tool=`` line."""

    lines = rendered.splitlines()
    gist_index = next(i for i, line in enumerate(lines) if line.startswith("gist"))
    tool_index = next(i for i, line in enumerate(lines) if line.startswith("# tool="))
    trailing: list[str] = []
    for line in lines[tool_index + 1 :]:
        if not line:
            break
        trailing.append(line)
    return lines[gist_index], trailing


def test_no_kind_has_a_bound_of_its_own() -> None:
    """NO-KIND-001: the same string renders the same row under any tool."""

    text = _snapshot_text(5_000)
    rows = {
        tool: _gist_and_guide(_rendered(_tool_result("m-1", tool=tool, gist=text)))
        for tool in (
            "PageHandle.aria_snapshot",
            "LocatorHandle.aria_snapshot",
            "LocatorHandle.text_content",
            "WebDownloadHandle.get",
            "an.unclassified.tool",
        )
    }

    assert len(set(map(repr, rows.values()))) == 1


def test_a_structured_read_is_shown_as_its_value_under_any_call_name() -> None:
    """NO-KIND-001: a list read and an email read show what the call returned."""

    records = [{"sequence": index, "text": f"log line {index}"} for index in range(3)]
    email = {"subject": "hi", "text": "body", "html": "<p>body</p>"}

    for tool, value in (
        ("ShellInvocationHandle.history", records),
        ("PageHandle.console_messages", records),
        ("EmailMessageHandle.get", email),
        ("an.unclassified.tool", email),
    ):
        gist_line, guide = _gist_and_guide(
            _rendered(_tool_result("m-1", tool=tool, gist=value))
        )

        assert gist_line == f"gist = {python_literal(value)}", tool
        assert guide == [], tool


def _snapshot_text(length: int) -> str:
    return " ".join(f"link-{index}" for index in range(length))[:length]


def test_a_rendered_snapshot_row_does_not_change_when_later_steps_snapshot() -> None:
    """BROWSER-SNAPSHOT-BUDGET-004: a row is a function of its own message alone."""

    snapshot = _tool_result(
        "m-3", tool="PageHandle.aria_snapshot", gist=_snapshot_text(20_000)
    )
    before = _rendered(snapshot, step_index=3)

    for step in range(4, 10):
        later = _tool_result(
            f"m-{step}",
            tool="PageHandle.aria_snapshot",
            gist=_snapshot_text(20_000 + step),
        )
        assert f"me.mailbox[{step}][0].gist" in _rendered(later, step_index=step)

    assert _rendered(snapshot, step_index=3) == before


# --- every-async-get-has-a-bounded-mailbox-row (ASYNCROW-001..007) -----------
#
# These rows are rendered through the real presentation pipeline with the live
# tool-docs snapshot, so the recorded call name (``shell.invocation.observe``)
# is resolved to the table's ``HandleType.method`` key exactly as a real Step
# resolves it, instead of being written into the fixture by hand.


@cache
def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry


def _view_context() -> AgentViewContext:
    return AgentViewContext(
        bounded_parent_previews=(),
        media_budget=None,
        timezone_policy=TimezonePolicy(),
        tool_docs_snapshot=_registry().build_tool_docs_snapshot(),
        endpoint_authorities=(),
        viewer_endpoint_id=None,
        requester_endpoint_id=None,
        work_item_goals=(),
    )


def _rendered_recorded_call(
    plugin: str,
    recorded_name: str,
    *,
    value: JsonValue = None,
    error: SyscallError | None = None,
) -> str:
    name = PluginName(plugin)
    definition = build_plugin_tool_result_definition(name, scope=MessageScope.CONTEXT)
    payload = PluginToolResultPayload(
        operation_id=OperationId("op-1"),
        tool_name=recorded_name,
        result=SyscallResult(value=value) if error is None else None,
        error=error,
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
    return render_one_item(
        definition=definition,
        presentation=build_plugin_tool_result_presentation(name),
        visibility=PLUGIN_TOOL_RESULT_VISIBILITY,
        message=message,
        context=_view_context(),
    )


def _without_tool_line(text: str) -> list[str]:
    return [line for line in text.splitlines() if not line.startswith("# tool=")]


def test_a_short_observe_renders_every_field_whole() -> None:
    observation = ShellInvocationObservation(
        status="pending", stdout_tail="building\n", stderr_tail="", note="running"
    ).model_dump(mode="json")

    rendered = _rendered_recorded_call(
        "tool-shell", "shell.invocation.observe", value=observation
    )

    assert '"stdout_tail": "building\\n"' in rendered
    assert '"note": "running"' in rendered


def test_a_download_path_renders_whole_through_the_real_pipeline() -> None:
    """ASYNCROW-003: a real path is verbatim and carries no footnote."""

    path = "/tmp/private/downloads/" + "a" * 200 + ".pdf"

    rendered = _rendered_recorded_call("tool-web", "web.download.get", value=path)

    lines = rendered.splitlines()
    assert f'gist = "{path}"' in lines
    assert "# tool=WebDownloadHandle.get" in lines


def test_a_download_path_renders_whole_in_a_crowded_step() -> None:
    path = "/tmp/private/downloads/report.pdf"
    message = _tool_result("m-1", tool="WebDownloadHandle.get", gist=path)

    rendered = _rendered(message, padding=60)

    assert f'gist = "{path}"' in rendered


def test_a_failed_terminal_read_renders_as_an_unclassified_failure_does() -> None:
    """ASYNCROW-004(a): classification adds nothing to a failure row."""

    error = SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("web_download_failed"),
        developer=DeveloperDiagnostic(
            summary="Web download 'abc' failed: HTTPStatusError"
        ),
        agent_sentence="The download failed with HTTP 404.",
        details={},
    )

    classified = _rendered_recorded_call("tool-web", "web.download.get", error=error)
    unclassified = _rendered_recorded_call("tool-web", "web.request", error=error)

    assert "# tool=WebDownloadHandle.get" in classified
    assert _without_tool_line(classified) == _without_tool_line(unclassified)
    assert "# error=The download failed with HTTP 404." in classified


def test_the_mcp_submission_acknowledgement_row_stays() -> None:
    """ASYNCROW-004(b): each call keeps its acknowledgement."""

    rendered = _rendered_recorded_call(
        "tool-mcp",
        "mcp.call",
        value={
            "type": "MCPCallHandle",
            "_is_handle": True,
            "handle_type": "MCPCallHandle",
            "handle_states": {"reference": "present", "result": "pending"},
            "operation": "call",
        },
    )

    assert (
        'gist = {"reference": "present", "result": "pending", "type": "MCPCallHandle"}'
    ) in rendered.splitlines()
