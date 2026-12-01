"""A NON_INTERACTIVE Run omits person-present requests from its Tool snapshot."""

from __future__ import annotations

from functools import cache

import pytest
from helpers.builtin_plugins import builtin_registry
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.plugin.interaction_protocol import (
    PERSON_PRESENT_HANDLE_TYPES,
    PERSON_PRESENT_METHODS,
    PERSON_PRESENT_TOOL_MODULE,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.visible_handles import (
    UserChannelHandle,
    UserChannelReplyHandle,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.primitive.identities import ContextId

_KEPT_ON_EVERY_TYPE = frozenset({"request_confirmation", "request_approval", "state"})
_CONTEXT_ID = ContextId("context-1")
_HANDLE_VALUES = (
    UserChannelHandle(channel_id="ch-1", owner_context_id=_CONTEXT_ID),
    UserChannelReplyHandle(
        channel_id="ch-1",
        owner_context_id=_CONTEXT_ID,
        reply_to_message_id="m-1",
    ),
    IMSessionHandle(
        owner_context_id=_CONTEXT_ID,
        platform="telegram",
        name="main",
        session_id="s-1",
    ),
)
_DEFAULT_SETTINGS = ExecutionSettings(interaction_mode=RunInteractionMode.INTERACTIVE)


@cache
def _registry() -> PluginRegistry:
    return builtin_registry()


def _run_configuration(
    interaction_mode: RunInteractionMode | None = None,
) -> ResolvedContext:
    record = ContextRecord(
        context_id=_CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Context",
        goal="Run",
        declarations=ContextDeclarations(
            settings=ExecutionSettings(interaction_mode=interaction_mode)
        ),
    )
    return resolve_context(ContextLineage(nodes=(record,)), defaults=_DEFAULT_SETTINGS)


def _interactive() -> ToolDocsSnapshot:
    return _registry().build_context_tool_docs_snapshot(
        _run_configuration(RunInteractionMode.INTERACTIVE)
    )


def _non_interactive() -> ToolDocsSnapshot:
    return _registry().build_context_tool_docs_snapshot(
        _run_configuration(RunInteractionMode.NON_INTERACTIVE)
    )


def _method_names(snapshot: ToolDocsSnapshot, handle_type: str) -> frozenset[str]:
    spec = next(
        item for item in snapshot.handle_specs if item.handle_type == handle_type
    )
    return frozenset(method.name for method in spec.methods)


class _SnapshotCtx:
    def __init__(self, snapshot: ToolDocsSnapshot) -> None:
        self.tool_docs_snapshot = snapshot


def test_non_interactive_catalog_omits_person_present_requests() -> None:
    interactive = _interactive()
    hidden = _non_interactive()

    assert PERSON_PRESENT_HANDLE_TYPES <= {
        spec.handle_type for spec in interactive.handle_specs
    }
    for handle_type in PERSON_PRESENT_HANDLE_TYPES:
        assert _method_names(hidden, handle_type) == (
            _method_names(interactive, handle_type) - PERSON_PRESENT_METHODS
        )
    assert set(hidden.withdrawn_modules) == (
        set(interactive.withdrawn_modules) | {PERSON_PRESENT_TOOL_MODULE}
    )
    assert _registry().withdrawn_tool_modules <= set(interactive.withdrawn_modules)
    # This fixture is Personal: role-withdrawn modules join run withdrawals.
    assert {"browser", "events"} <= set(interactive.withdrawn_modules)
    assert not {"browser", "events"} & interactive.module_nodes.keys()


def test_non_interactive_keeps_confirmation_send_and_reply() -> None:
    hidden = _non_interactive()

    for handle_type in PERSON_PRESENT_HANDLE_TYPES:
        assert _KEPT_ON_EVERY_TYPE <= _method_names(hidden, handle_type)
    assert "send" in _method_names(hidden, "UserChannelHandle")
    assert "send" in _method_names(hidden, "IMSessionHandle")
    assert "reply" in _method_names(hidden, "UserChannelReplyHandle")


@pytest.mark.parametrize("handle", _HANDLE_VALUES, ids=lambda item: type(item).__name__)
@pytest.mark.parametrize("method", sorted(PERSON_PRESENT_METHODS))
def test_non_interactive_getattr_of_person_present_request_is_attribute_error(
    handle: BaseHandle, method: str
) -> None:
    set_sandbox_ctx(_SnapshotCtx(_non_interactive()))

    assert hasattr(handle, method) is False
    with pytest.raises(AttributeError, match=method):
        getattr(handle, method)


@pytest.mark.parametrize("handle", _HANDLE_VALUES, ids=lambda item: type(item).__name__)
def test_non_interactive_getattr_of_confirmation_stays(handle: BaseHandle) -> None:
    set_sandbox_ctx(_SnapshotCtx(_non_interactive()))

    assert hasattr(handle, "request_confirmation") is True
    assert hasattr(handle, "request_approval") is True


@pytest.mark.parametrize("handle", _HANDLE_VALUES, ids=lambda item: type(item).__name__)
@pytest.mark.parametrize("method", sorted(PERSON_PRESENT_METHODS))
def test_interactive_getattr_of_person_present_requests_stays(
    handle: BaseHandle, method: str
) -> None:
    set_sandbox_ctx(_SnapshotCtx(_interactive()))

    assert hasattr(handle, method) is True


def test_a_sandbox_without_a_snapshot_keeps_the_live_type() -> None:
    class _Bare:
        context_id = _CONTEXT_ID
        run_id = "run-1"

    set_sandbox_ctx(_Bare())
    handle = UserChannelHandle(channel_id="ch-1", owner_context_id=_CONTEXT_ID)

    assert hasattr(handle, "request_input") is True
    assert hasattr(handle, "send") is True


def test_an_unstated_context_resolves_to_the_interactive_run_snapshot() -> None:
    unstated = _registry().build_context_tool_docs_snapshot(_run_configuration())
    interactive = _interactive()

    assert unstated.model_dump(mode="python") == interactive.model_dump(mode="python")
