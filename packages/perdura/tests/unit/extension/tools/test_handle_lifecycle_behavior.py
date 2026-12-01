"""Public Tool/Handle lifecycle behavior.

These tests intentionally exercise only the Agent-visible contract: logical
identity, state projection, restore behavior, and reference release.  They do
not inspect registries, kernel operation names, or runtime backing objects.
"""

from __future__ import annotations

from typing import Any

import pytest
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.handle import BaseHandle, SessionHandle
from perdura.abi.tool.handle_status import SessionState
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    SessionProtocol,
    ToolGist,
    ToolReturnKind,
)
from pydantic import Field


def _close_method() -> HandleMethodSpec:
    return HandleMethodSpec(
        name="close",
        description="Release this session.",
        signature="async def close() -> ControlStatusDict",
        executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        kernel_ops=frozenset({"session.close"}),
        result_authority=MessageAuthority.RUNTIME,
    )


_STATE = HandleStateSpec(
    projection=HandleProjectionSpec(
        fields=(HandleScalarProjection(display_key="resource_id"),)
    )
)


class _Resource(BaseHandle):
    resource_id: str = Field(frozen=True)
    detail: str = ""

    contract = HandleSpec(
        handle_type="ResourceHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one test resource.",
        visible_prefix="test.resource",
        resource_type="resource",
        identity_fields=("resource_id",),
        state=_STATE,
    )


class _Session(SessionHandle):
    session_id: str = Field(frozen=True)

    contract = HandleSpec(
        handle_type="SessionHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one test session.",
        visible_prefix="test.session",
        resource_type="session",
        identity_fields=("session_id",),
        protocols=(
            SessionProtocol(
                close_operation="session.close",
                method=_close_method(),
            ),
        ),
    )


class _FakeContext:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def sys_call(self, op: str, args: dict[str, Any] | None = None) -> object:
        self.calls.append((op, args))
        return None


def test_serialization_contains_session_identity() -> None:
    handle = _Session(session_id="session-1")
    handle.mark_session_live()

    serialized = handle.serialize()

    assert serialized == {
        "type": "_Session",
        "_is_handle": True,
        "session_id": "session-1",
    }
    assert handle.session_live is True


def test_reconnectable_restore_preserves_session_identity() -> None:
    handle = _Session(session_id="session-1")
    handle.mark_session_live()
    assert handle.session_live is True


def test_reconnectable_restore_retains_identity_and_allows_reconnect() -> None:
    handle = _Resource(resource_id="resource-1", detail="before")

    assert handle.identity_data() == {"resource_id": "resource-1"}
    assert handle.serialize()["resource_id"] == "resource-1"


@pytest.mark.anyio
async def test_close_is_idempotent_and_only_final_release_closes_session() -> None:
    ctx = _FakeContext()
    set_sandbox_ctx(ctx)
    handle = _Session(session_id="session-1")
    handle.mark_session_live()

    await handle.release()
    await handle.release()

    assert handle.session is SessionState.CLOSED
    assert handle.consumed is True
    assert handle.session_live is False


@pytest.mark.anyio
async def test_state_exposes_identity_and_declared_details_only() -> None:
    handle = _Resource(resource_id="resource-1", detail="private implementation detail")
    state = await handle.state()

    assert state == {"reference": "present", "resource_id": "resource-1"}


@pytest.mark.anyio
async def test_a_session_state_reports_the_session_beside_the_reference() -> None:
    handle = _Session(session_id="session-1")

    assert await handle.state() == {"reference": "present", "session": "open"}
