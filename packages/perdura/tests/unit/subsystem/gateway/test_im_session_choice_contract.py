"""Contract tests for IM profile / session primary keys and tool effects.

These tests pin the session identity contract:

- an IM *profile* is keyed by ``(platform, profile_name)``; ``connection_id`` is
  metadata, not part of the primary key;
- a concrete IM *session* is keyed by the 3-tuple
  ``(platform, profile_name, provider_session_id)``; platform threading is a
  message property, never part of endpoint identity.

The file is a self-contained artifact: it imports only the production symbols
under test and constructs its own handles.
"""

from __future__ import annotations

import pytest
from perdura.abi.tool.specification import ToolEffect
from perdura.plugins.builtin.im.im import (
    IMConfiguredProfileHandle,
    ListConfiguredTool,
)
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.primitive.identities import ContextId


def _session(
    *,
    platform: str = "telegram",
    name: str = "ops",
    session_id: str,
    title: str = "",
) -> IMSessionHandle:
    return IMSessionHandle(
        owner_context_id=ContextId("context-1"),
        platform=platform,
        name=name,
        session_id=session_id,
        channel_id="",
        status="discovered",
        title=title,
    )


def test_profile_primary_key_includes_owning_context() -> None:
    identity_fields = IMConfiguredProfileHandle.contract.identity_fields
    assert identity_fields == ("platform", "name", "owner_context_id")


def test_session_primary_key_is_the_three_tuple() -> None:
    session = _session(session_id="chat-1")
    assert (session.platform, session.name, session.session_id) == (
        "telegram",
        "ops",
        "chat-1",
    )
    identity_fields = IMSessionHandle.contract.identity_fields
    for pk_field in ("platform", "name", "session_id"):
        assert pk_field in identity_fields


# ── Tool effect classification (a WorkItem completes against the world) ───────
#
# These pin which im tools are observation-safe (usable inside a check
# context) versus mutating (absent from a check context by default).


def _profile_method_effect(method_name: str) -> ToolEffect:
    for method in IMConfiguredProfileHandle.contract.methods:
        if method.name == method_name:
            return method.effect
    raise AssertionError(
        f"IMConfiguredProfileHandle has no registered method {method_name!r}"
    )


def test_list_configured_tool_is_observation_safe() -> None:
    """Listing configured profiles is a pure backend-authoritative read."""
    assert ListConfiguredTool.contract.effect is ToolEffect.OBSERVE


def test_profile_sessions_is_observation_safe() -> None:
    """sessions() is a read-only discovery view; it does not connect."""
    assert _profile_method_effect("sessions") is ToolEffect.OBSERVE


@pytest.mark.parametrize("method_name", ["activate_for_context", "disconnect"])
def test_profile_state_changing_methods_are_mutating(method_name: str) -> None:
    assert _profile_method_effect(method_name) is ToolEffect.MUTATE
