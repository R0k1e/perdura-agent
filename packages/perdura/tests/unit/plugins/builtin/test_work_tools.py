"""Work commands carry the exact Context and WorkItem identity."""

from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle


def test_work_identity_keeps_its_exact_context() -> None:
    handle = WorkItemHandle(context_id="opaque-context", work_item_id="opaque-work")
    assert WorkItemHandle.reopen.build_handle_method_data(handle, {}) == {
        "context_id": "opaque-context",
        "work_item_id": "opaque-work",
    }
