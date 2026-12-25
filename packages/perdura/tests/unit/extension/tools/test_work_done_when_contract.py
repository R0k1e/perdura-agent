"""done_when contracts advertise the 1-element list form and real limits."""

from __future__ import annotations

import typing

from perdura.abi.execution.work_claim import MAX_CLAIM_CLAUSES, MAX_CLAIM_UTF8_BYTES
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.plugins.builtin.work.tools.work_tool_defs import WorkCreateTool


def _handle_method(handle_cls: type[object], name: str):
    return next(
        method
        for method in handle_cls.contract.custom_methods  # type: ignore[attr-defined]
        if method.name == name
    )


def test_done_when_signatures_and_call_annotations_accept_single_sentence_list() -> (
    None
):
    expected = "done_when: str | list[str] | None = None"
    assert expected in WorkCreateTool.contract.signature
    assert expected in _handle_method(WorkItemHandle, "update").signature
    assert expected in _handle_method(AgentHandle, "delegate").signature

    hints = typing.get_type_hints(WorkCreateTool.__call__)
    assert "list[str]" in str(hints["done_when"])


def test_done_when_descriptions_state_real_limits() -> None:
    create_desc = WorkCreateTool.contract.description
    update_desc = _handle_method(WorkItemHandle, "update").description

    for desc in (create_desc, update_desc):
        assert str(MAX_CLAIM_CLAUSES) in desc
        assert str(MAX_CLAIM_UTF8_BYTES) in desc
        assert "UTF-8" in desc
        assert "mapping" in desc.lower()
        assert "empty" in desc.lower()


def test_update_accepts_single_sentence_list_payload() -> None:
    handle = WorkItemHandle(
        work_item_id="work-1",
        context_id="ctx-1",
        goal="Ship report",
    )
    payload = WorkItemHandle.update.build_handle_method_data(
        handle,
        {"done_when": ["the report is published"]},
    )
    assert payload["done_when"] == ["the report is published"]
