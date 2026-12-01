"""The base instruction sends the Agent to view what it produced before describing it."""

from __future__ import annotations

import pytest
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.ablation_surfaces import WORK_TOOL_MODULE
from perdura.kernel.execution.agent_projection import (
    load_agent_definition,
    project_agent_definition,
)


@pytest.mark.parametrize(
    "withdrawn",
    [(), ("browser",), (WORK_TOOL_MODULE,), (WORK_TOOL_MODULE, "browser")],
    ids=str,
)
def test_every_configuration_names_show_for_viewing(
    withdrawn: tuple[str, ...],
) -> None:
    definition = load_agent_definition(step_compute_seconds=60.0)
    text = "\n".join(
        project_agent_definition(
            base_instructions=definition.base_instructions,
            tool_docs_snapshot=ToolDocsSnapshot(withdrawn_modules=withdrawn),
            taught_passages=definition.taught_passages,
        ).base_instructions
    )

    assert "await show(path=" in text
