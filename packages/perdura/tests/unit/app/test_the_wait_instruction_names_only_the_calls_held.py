"""The base instruction names a wait call only in a run that holds its module."""

from __future__ import annotations

import pytest
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.ablation_surfaces import WORK_TOOL_MODULE
from perdura.kernel.execution.agent_projection import (
    load_agent_definition,
    project_agent_definition,
)

_PAGE_WAITS = ("page.wait_for_function", "locator.wait_for")
_FILE_WAIT = "events.source.file"
_TIMER_WAIT = "events.source.timer"


def _static(*withdrawn: str) -> str:
    definition = load_agent_definition(step_compute_seconds=60.0)
    return "\n".join(
        project_agent_definition(
            base_instructions=definition.base_instructions,
            tool_docs_snapshot=ToolDocsSnapshot(withdrawn_modules=withdrawn),
            taught_passages=definition.taught_passages,
        ).base_instructions
    )


@pytest.mark.parametrize(
    "withdrawn",
    [
        (),
        ("browser",),
        ("events.source.file",),
        ("events.source.timer",),
        ("browser", "events.source.file", "events.source.timer"),
        (WORK_TOOL_MODULE,),
        (WORK_TOOL_MODULE, "browser", "events.source.file", "events.source.timer"),
    ],
    ids=str,
)
def test_each_run_names_only_the_wait_calls_it_holds(
    withdrawn: tuple[str, ...],
) -> None:
    text = _static(*withdrawn)
    work_held = WORK_TOOL_MODULE not in withdrawn
    browser_held = "browser" not in withdrawn
    events_held = "events.source.file" not in withdrawn
    timer_held = "events.source.timer" not in withdrawn

    assert all(call in text for call in _PAGE_WAITS) is (work_held and browser_held)
    assert (_FILE_WAIT in text) is (work_held and events_held)
    assert (_TIMER_WAIT in text) is (work_held and timer_held)
    assert "suspend(timeout=...)" in text
