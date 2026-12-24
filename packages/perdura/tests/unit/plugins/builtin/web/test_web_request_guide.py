"""web.request mailbox guide follows kind json and kind binary."""

from __future__ import annotations

import pytest
from helpers.result_gist import result_gist
from perdura.abi.execution.syscall import SyscallResult
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.plugins.builtin.web.driver import WebRequestHandle
from perdura.plugins.builtin.web.request_guide import (
    WEB_TOOL_RESULT,
    web_request_payload_guide,
    web_request_result_guide,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)


def _result(tool_name: str, value: object) -> PluginToolResultPayload:
    return PluginToolResultPayload(
        operation_id=OperationId("operation-1"),
        tool_name=tool_name,
        result=SyscallResult(value=value),
    )


def _message(payload: PluginToolResultPayload) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("web-tool-result"),
            name=WEB_TOOL_RESULT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:syscall"),
            ),
            at=OccurredAt(1.0),
        ),
        data=payload,
    )


def _response(kind: str, **body: object) -> dict[str, object]:
    return {
        "status_code": 200,
        "reason": "OK",
        "ok": True,
        "url": "https://example.test/resource",
        "headers": {},
        "cookies": {},
        "history": [],
        "encoding": None if kind == "binary" else "utf-8",
        "elapsed": 0.1,
        "content_type": "application/octet-stream",
        "kind": kind,
        "size_bytes": 10,
        "body": "inline",
        "json": None,
        "text": None,
        "content_path": None,
        **body,
    }


_LARGE_OBJECT = {"rows": [{"id": index, "name": f"row {index}"} for index in range(60)]}
_LARGE_TEXT = "line of text\n" * 80


def _get_row(response: dict[str, object]) -> PluginToolResultPayload:
    """The row of ``WebRequestHandle.get`` for one response, as its tool authors it."""

    return _result("web.request.get", result_gist(WebRequestHandle, response))


@pytest.mark.parametrize(
    "body",
    [{"json": {"value": "ok"}}, {"json": _LARGE_OBJECT}],
    ids=["small-response", "digested-response"],
)
def test_a_json_response_row_has_one_guide_whether_or_not_it_is_digested(
    body: dict[str, object],
) -> None:
    payload = _get_row(_response("json", **body))

    guides = web_request_payload_guide(payload)

    assert guides == ()
    assert web_request_result_guide(_message(payload), AgentViewContext()) == guides


@pytest.mark.parametrize("kind", ["binary", "text", "json"])
def test_a_row_whose_body_is_a_file_carries_the_file_guide(kind: str) -> None:
    json_guides = web_request_payload_guide(_get_row(_response("json", json={})))
    file_guides = web_request_payload_guide(
        _get_row(_response(kind, body="file", content_path="/task/downloads/paper.pdf"))
    )

    assert file_guides == json_guides == ()


@pytest.mark.parametrize(
    "body",
    [{"text": "ok"}, {"text": _LARGE_TEXT}],
    ids=["small-response", "digested-response"],
)
def test_a_text_response_row_has_no_guide(body: dict[str, object]) -> None:
    assert web_request_payload_guide(_get_row(_response("text", **body))) == ()


def test_other_web_rows_and_other_plugins_emit_no_guide() -> None:
    json_response = _response("json", json=_LARGE_OBJECT)
    search = _result("web.search.get", {"query": "q", "results": []})
    other_name = Message(
        meta=MessageMeta(
            id=MessageId("other"),
            name=parse_message_name("plugin.tool-task.tool_result"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:syscall"),
            ),
            at=OccurredAt(1.0),
        ),
        data=_get_row(json_response),
    )

    assert web_request_payload_guide(search) == ()
    assert web_request_result_guide(other_name, AgentViewContext()) == ()
