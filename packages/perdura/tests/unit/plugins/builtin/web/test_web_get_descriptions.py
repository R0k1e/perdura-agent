"""Each web handle's description states what awaiting that handle returns."""

from __future__ import annotations

from perdura.plugins.builtin.web.driver import WebRequestHandle, WebSearchHandle


def test_body_storage_is_described_on_request_only() -> None:
    assert "content_path" in WebRequestHandle.contract.description
    assert "content_path" not in WebSearchHandle.contract.description


def test_no_result_description_promises_a_retry_policy() -> None:
    for handle in (WebRequestHandle, WebSearchHandle):
        assert "retried" not in handle.contract.description
