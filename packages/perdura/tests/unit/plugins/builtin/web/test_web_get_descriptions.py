"""Each web handle's get description states what that handle returns."""

from __future__ import annotations

from perdura.plugins.builtin.web.driver import WebRequestHandle, WebSearchHandle


def _get_description(handle: type) -> str:
    for protocol in handle.contract.protocols:
        method = getattr(protocol, "method", None)
        if method is not None and method.name == "get":
            return method.description
    raise AssertionError("no get method")


def test_body_storage_is_described_on_request_only() -> None:
    assert "content_path" in _get_description(WebRequestHandle)
    assert "content_path" not in _get_description(WebSearchHandle)


def test_no_get_description_promises_a_retry_policy() -> None:
    for handle in (WebRequestHandle, WebSearchHandle):
        assert "retried" not in _get_description(handle)
