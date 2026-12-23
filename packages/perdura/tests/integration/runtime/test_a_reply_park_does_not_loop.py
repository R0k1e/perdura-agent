"""A model that only ever replies with text and no call does not loop.

A native inference ends at its first reply that calls no tool: a model that
ignores ``tool_choice=required`` and answers the bare text "3" (the shape an
evaluation run once repeated through more than one hundred turns) is asked
once, and the reply is recorded as the inference's note.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.recorded_run import run_and_record

_REPLY = "3"


@pytest.mark.anyio
async def test_a_native_text_only_answer_ends_its_inference_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_REPLY,),
        task="respond with a text-only answer",
    )

    assert recorded.result.error is None
    assert recorded.inference.request_count == 1
    assert recorded.state.code_runs.records == ()
    assert [note.text for note in recorded.state.code_runs.notes] == [_REPLY]


pytestmark = pytest.mark.contract_family("runtime.execution")
