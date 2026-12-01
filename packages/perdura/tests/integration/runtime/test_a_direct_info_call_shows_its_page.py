"""A direct man() call shows its page as the Step's output, unredacted.

INFO-SHOWN-001/002/003/004: a documented name
renders its documented page in a Step, a direct call shows that page as the
Step's own output, bounded as `print` is and minting no Mailbox row, and the page's own
method signatures reach the Agent unredacted because a reported outcome is never
redacted against itself.

Driven over the production stack -- the worker lane HTTP host, real sandbox subprocess,
scripted inference server -- and read at the boundary the Provider was shown:
the next Step's recorded prompt context.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_app import (
    read_test_context_steps,
    read_test_run_step_context,
    read_test_run_step_detail,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    written_report_turn,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
)
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.contracts.dashboard.steps import (
    DashboardStepFullContextView,
)
from perdura.sdk import (
    ContextCompletionReport,
    ContextId,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.execution"),
]

_TOOL_RESULT = "plugin.primitives.tool_result"

# The Step's whole block is one bare call: no print, no show, no assignment.
_BARE_INFO_PROGRAM = execute_python_turn(
    "Reading the shell module contract.",
    """await man("shell")""",
)

_RETURN_PROGRAM = execute_python_turn(
    "Reporting that the page was read.",
    """return {"read": True}""",
)

# A documented module name the sandbox also binds as an object, and a Handle
# type that is not a public name.
_DOCUMENTED_NAMES_PROGRAM = execute_python_turn(
    "Reading several documentation pages.",
    """def summarize(rows: list) -> int:
    return len(rows)

shell_doc = await man("shell")
mcp_doc = await man("mcp")
skill_doc = await man("skill")
handle_doc = await man("PageHandle")
browser_doc = await man("browser")
method_doc = await man("PageHandle.goto")
report = {
    "shell_kind": shell_doc.kind,
    "shell_handles": sorted(handle.name for handle in shell_doc.handles),
    "mcp_kind": mcp_doc.kind,
    "skill_kind": skill_doc.kind,
    "handle_kind": handle_doc.kind,
    "browser_kind": browser_doc.kind,
    "browser_handles": sorted(handle.name for handle in browser_doc.handles),
    "method_kind": method_doc.kind,
}""",
)

# A name only this Agent's namespace binds, read in the Step after the one
# that bound it, so its provenance is a committed fact.
_AGENT_FUNCTION_PROGRAM = execute_python_turn(
    "Reading the documentation of my own function.",
    """function_doc = await man("summarize")
report = {**report, "function_text": str(function_doc)}
""",
)


async def _run_program(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    *,
    turns: tuple[str, ...],
    task: str,
) -> ContextCompletionReport:
    lane_inference.load(turns)
    return await execute_agent_program(
        host.sdk,
        task,
        permissions=PermissionRulesDraft(),
    )


async def _step_context(
    store_root: Path,
    run: ContextCompletionReport,
    *,
    step_after: int,
) -> DashboardStepFullContextView:
    context_id = ContextId(str(run.context_id))
    steps = await read_test_context_steps(store_root, context_id)
    assert len(steps) > step_after, steps
    return await read_test_run_step_context(
        store_root, context_id, steps[step_after].run_id, steps[step_after].step_id
    )


def _info_rows(context: DashboardStepFullContextView) -> list[AgentVisibleMessage]:
    assert context.mailbox_items is not None
    return [
        item.message
        for item in context.mailbox_items
        if str(item.message.meta.name) == _TOOL_RESULT
        and item.message.data.get("tool") == "info"
    ]


def _rendered_prompt(context: DashboardStepFullContextView) -> str:
    return "\n".join(
        message.content
        for message in context.full_context
        if isinstance(message.content, str)
    )


async def test_a_documented_name_renders_its_page_in_a_step(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    """INFO-SHOWN-001: a documented module name is the page, not the object."""

    run = await _run_program(
        host,
        lane_inference,
        turns=(
            _DOCUMENTED_NAMES_PROGRAM,
            _AGENT_FUNCTION_PROGRAM,
            # `man` shows its page, so the report is written and returned by
            # a Step of its own.
            written_report_turn(),
        ),
        task="read the documented pages of three folded modules",
    )
    report = await host.read(
        read_written_json_object,
        ContextId(str(run.context_id)),
        context="documented name pages",
    )

    # The module names the sandbox also binds as objects render their module
    # page, with every tool signature and every reachable Handle: the
    # `_render_module_like` fallback carries neither.
    assert report["shell_kind"] == "module"
    assert report["mcp_kind"] == "module"
    assert report["skill_kind"] == "module"
    assert report["shell_handles"] == [
        "ShellInvocationHandle",
        "ShellSessionHandle",
    ]

    # Handle pages retain their registered catalog identity.
    assert report["handle_kind"] == "handle"
    assert report["browser_kind"] == "module"
    assert report["browser_handles"] == [
        "BrowserSession",
        "BrowserWaitHandle",
        "KeyboardHandle",
        "LocatorHandle",
        "MouseHandle",
        "PageHandle",
        "TouchscreenHandle",
    ]
    assert report["method_kind"] == "handle_method"

    # A name only the Agent's namespace binds keeps its object rendering and
    # its provenance.
    function_text = report["function_text"]
    assert isinstance(function_text, str)
    assert "summarize" in function_text


async def test_a_direct_call_shows_the_page_as_the_steps_own_output(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    """INFO-PAGE-IS-THE-STEPS-OUTPUT, and INFO-SHOWN-004: nothing is redacted."""

    run = await _run_program(
        host,
        lane_inference,
        turns=(_BARE_INFO_PROGRAM, _RETURN_PROGRAM),
        task="read one module page with a bare info call",
    )
    context = await host.read(_step_context, run, step_after=1)

    # The page is something the Agent asked to see, not a tool result: the
    # Step that called info leaves no Mailbox row for it.
    assert _info_rows(context) == []

    # The Step's block called neither print nor show, and the page reaches the
    # next Step as that Step's own output, signatures included and unredacted.
    prompt = _rendered_prompt(context)
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    source_step = steps[0]
    detail = await host.read(
        read_test_run_step_detail,
        ContextId(run.context_id),
        source_step.run_id,
        source_step.step_id,
    )
    assert detail.text_output is not None
    recorded_page = detail.text_output.text
    assert recorded_page
    assert recorded_page in prompt
