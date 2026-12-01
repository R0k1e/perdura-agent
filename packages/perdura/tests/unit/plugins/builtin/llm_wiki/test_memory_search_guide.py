"""wiki.search tool-result contributor injects no retry Guide."""

from __future__ import annotations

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
from perdura.plugins.builtin.llm_wiki.memory_search_guide import (
    LLM_WIKI_TOOL_RESULT,
    memory_search_payload_guidance,
    memory_search_result_guide,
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
            id=MessageId("llm-wiki-tool-result"),
            name=LLM_WIKI_TOOL_RESULT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:syscall"),
            ),
            at=OccurredAt(1.0),
        ),
        data=payload,
    )


def test_empty_search_hits_emit_no_guide() -> None:
    payload = _result("wiki.search", [])

    assert memory_search_payload_guidance(payload) == ()
    assert memory_search_result_guide(_message(payload), AgentViewContext()) == ()


def test_non_empty_search_result_emits_no_guide() -> None:
    payload = _result(
        "wiki.search",
        [{"entry": {"path": "projects/perdura/okf-gaps"}, "score": 1.0}],
    )

    assert memory_search_payload_guidance(payload) == ()


def test_other_memory_tools_and_non_list_results_emit_no_guide() -> None:
    write = _result("wiki.write", {"path": "projects/perdura/okf-gaps"})
    read = _result("wiki.read", {"path": "projects/perdura/okf-gaps"})
    non_list = _result("wiki.search", {"unexpected": "shape"})

    assert memory_search_payload_guidance(write) == ()
    assert memory_search_payload_guidance(read) == ()
    assert memory_search_payload_guidance(non_list) == ()


def test_other_message_names_emit_no_guide() -> None:
    payload = _result("wiki.search", [])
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
        data=payload,
    )

    assert memory_search_result_guide(other_name, AgentViewContext()) == ()
