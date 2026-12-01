"""A successful show reaches the Mailbox once, not twice (SHOW-ONE-004).

``observation.show`` (a value) and
``plugin.tool-file.shown`` (a path or bytes) already carry a successful
show's content, so ``plugin.tool-file.tool_result`` is admitted only for a
refused or failed show. The recorded call name is what the runtime reports for
the registered tool -- every name below comes from the registry, never from a
literal that could outlive a rename of the primitive.
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_visibility import MessageVisibilityContext
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
    build_plugin_tool_result_presentation_registration,
)
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.specification import ToolGist, ToolTier
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.plugins.builtin.file.driver import DIRECTORY_SHOW_MEDIA_TYPE
from perdura.plugins.builtin.file.file_ops import ShowTool
from perdura.plugins.builtin.file.tool_result_visibility import (
    TOOL_FILE_TOOL_RESULT_ADMIT,
    admits_only_a_refused_or_failed_show,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RuntimeComponentId,
)
from pydantic import BaseModel

_TOOL_FILE = PluginName("tool-file")
_OTHER_PLUGIN = PluginName("other-plugin")


class _EmptyCommittedState(BaseModel):
    """A trivial concrete stand-in; the predicate under test never reads it."""


class _OtherPluginTool(Tool):
    contract = tool_contract(
        name="other_read",
        description="Return one test response.",
        signature="await other_read() -> dict[str, object]",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> dict[str, object]:
        return {}


_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("actor:context:run"),
)
_CONTEXT = MessageVisibilityContext(
    context_id=ContextId("context-1"), committed_state=_EmptyCommittedState()
)
_FAILURE = SyscallError(
    category=SyscallErrorCategory.VALIDATION,
    code="not_found",
    developer=DeveloperDiagnostic(summary="No such file."),
    agent_sentence="No such file.",
    details={},
)
_RESULT_VALUES = st.dictionaries(
    st.text(min_size=1, max_size=8),
    st.one_of(st.text(max_size=12), st.integers(), st.booleans(), st.none()),
    max_size=4,
)


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    registry.register_top_level_tools(tools=(ShowTool,), owner=str(_TOOL_FILE))
    registry.register_top_level_tools(
        tools=(_OtherPluginTool,), owner=str(_OTHER_PLUGIN)
    )
    return registry


def _names_owned_by(registry: PluginRegistry, owner: PluginName) -> tuple[str, ...]:
    return tuple(
        spec.qualified_name
        for spec in registry.iter_tool_specs()
        if registry.resolve_visible_tool_result_owner(spec.qualified_name) == owner
    )


def _message(payload: PluginToolResultPayload) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("show-result"),
            name=parse_message_name("plugin.tool-file.tool_result"),
            source=_SOURCE,
            at=OccurredAt(1.0),
        ),
        data=payload,
    )


def _succeeded(tool_name: str, value: dict[str, object]) -> Message:
    return _message(
        PluginToolResultPayload(
            operation_id=OperationId("op-1"),
            tool_name=tool_name,
            result=SyscallResult(value=value),
        )
    )


def _failed(tool_name: str) -> Message:
    return _message(
        PluginToolResultPayload(
            operation_id=OperationId("op-1"),
            tool_name=tool_name,
            error=_FAILURE,
        )
    )


def test_the_tool_file_plugin_owns_the_show_primitive_under_its_recorded_name() -> None:
    assert _names_owned_by(_registry(), _TOOL_FILE) == (
        ShowTool.contract.qualified_name,
    )


@given(value=_RESULT_VALUES)
def test_a_successful_call_to_a_tool_the_plugin_owns_is_not_admitted(
    value: dict[str, object],
) -> None:
    for name in _names_owned_by(_registry(), _TOOL_FILE):
        assert (
            admits_only_a_refused_or_failed_show(_succeeded(name, value), _CONTEXT)
            is False
        )


def test_a_failed_call_to_a_tool_the_plugin_owns_is_admitted() -> None:
    for name in _names_owned_by(_registry(), _TOOL_FILE):
        assert admits_only_a_refused_or_failed_show(_failed(name), _CONTEXT) is True


@given(value=_RESULT_VALUES)
def test_a_successful_call_to_another_plugins_tool_is_admitted(
    value: dict[str, object],
) -> None:
    for name in _names_owned_by(_registry(), _OTHER_PLUGIN):
        assert (
            admits_only_a_refused_or_failed_show(_succeeded(name, value), _CONTEXT)
            is True
        )


def test_an_unattachable_show_result_is_admitted() -> None:
    media_type = "application/octet-stream"
    sentence = (
        "The active model cannot attach media_type "
        f"{media_type!r}. No content from this file is included."
    )
    (show,) = _names_owned_by(_registry(), _TOOL_FILE)
    admitted = {
        "type": "text",
        "media_type": media_type,
        "filename": "blob.bin",
        "text": sentence,
        "offset": 0,
        "limit": len(sentence),
        "total": len(sentence),
        "truncated": False,
        "next_offset": None,
    }
    ordinary = {
        "type": "text",
        "media_type": "text/plain",
        "filename": "notes.txt",
        "text": sentence,
        "offset": 0,
        "limit": len(sentence),
        "total": len(sentence),
        "truncated": False,
        "next_offset": None,
    }

    assert admits_only_a_refused_or_failed_show(_succeeded(show, admitted), _CONTEXT)
    assert (
        admits_only_a_refused_or_failed_show(_succeeded(show, ordinary), _CONTEXT)
        is False
    )


def test_a_directory_listing_show_result_is_admitted() -> None:
    listing = "note.txt file 8"
    (show,) = _names_owned_by(_registry(), _TOOL_FILE)
    admitted = {
        "type": "text",
        "media_type": DIRECTORY_SHOW_MEDIA_TYPE,
        "filename": "laws",
        "text": listing,
        "offset": 0,
        "limit": len(listing),
        "total": len(listing),
        "truncated": False,
        "next_offset": None,
    }
    ordinary = {
        "type": "text",
        "media_type": "text/plain",
        "filename": "notes.txt",
        "text": listing,
        "offset": 0,
        "limit": len(listing),
        "total": len(listing),
        "truncated": False,
        "next_offset": None,
    }

    assert admits_only_a_refused_or_failed_show(_succeeded(show, admitted), _CONTEXT)
    assert (
        admits_only_a_refused_or_failed_show(_succeeded(show, ordinary), _CONTEXT)
        is False
    )


def test_the_registered_condition_is_the_predicate_under_test() -> None:
    assert TOOL_FILE_TOOL_RESULT_ADMIT.predicate is admits_only_a_refused_or_failed_show


def test_the_shared_condition_still_applies_beside_the_plugins_own() -> None:
    """A Plugin's own condition narrows the shared one; it cannot widen it.

    The file condition admits every failed call, while a HandleNotReady read
    is refused for every Plugin.
    """

    registration = build_plugin_tool_result_presentation_registration(
        _TOOL_FILE, admit=TOOL_FILE_TOOL_RESULT_ADMIT
    )
    admit = registration.visibility.admit
    assert admit is not None
    (show,) = _names_owned_by(_registry(), _TOOL_FILE)
    not_ready = _message(
        PluginToolResultPayload(
            operation_id=OperationId("op-1"),
            tool_name=show,
            error=_FAILURE.model_copy(
                update={"details": {"exception_type": "HandleNotReady"}}
            ),
        )
    )

    assert admit.predicate(_failed(show), _CONTEXT) is True
    assert admit.predicate(not_ready, _CONTEXT) is False
    assert admit.predicate(_succeeded(show, {}), _CONTEXT) is False
