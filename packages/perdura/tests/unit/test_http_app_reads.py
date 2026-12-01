"""A test read requires the Host that owns its store to remain live."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_app import (
    read_test_context_state,
    read_test_context_step_context,
    read_test_context_step_detail,
    read_test_context_steps,
    read_test_contextdir_file,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.primitive.identities import ContextId, StepId

_CONTEXT = ContextId("context")
_STEP = StepId("step")


@pytest.mark.parametrize(
    ("reader", "arguments"),
    [
        pytest.param(read_test_context_steps, (_CONTEXT,), id="steps"),
        pytest.param(
            read_test_context_step_detail, (_CONTEXT, _STEP), id="step-detail"
        ),
        pytest.param(
            read_test_context_step_context, (_CONTEXT, _STEP), id="step-context"
        ),
        pytest.param(
            read_test_contextdir_file,
            (_CONTEXT, "report.json"),
            id="private-file",
        ),
        pytest.param(read_test_context_state, (_CONTEXT,), id="context-state"),
    ],
)
async def test_a_read_without_a_live_host_names_the_store(
    tmp_path: Path, reader, arguments
) -> None:
    store_root = tmp_path / "closed-instance"
    with pytest.raises(RuntimeError) as failure:
        await reader(store_root, *arguments)
    assert str(store_root) in str(failure.value)


async def test_a_report_without_a_live_host_names_the_store(tmp_path: Path) -> None:
    store_root = tmp_path / "closed-instance"
    with pytest.raises(RuntimeError) as failure:
        await read_written_json_object(store_root, _CONTEXT, context="closed report")
    assert str(store_root) in str(failure.value)
