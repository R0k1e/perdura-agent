"""A control-plane call answers with the status it left.

Scenarios: CTRL-001-SESSION-CLOSE-RETURNS-STATUS,
CTRL-002-CANCEL-RETURNS-STATUS, CTRL-003-UNSUBSCRIBE-RETURNS-STATUS.

The two generic implementations that own ``close`` and ``cancel`` are driven
through the public handle call with only the kernel-operation edge substituted.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from helpers.direct_tool_invoker import direct_tool_invoker
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.handle import BaseHandle, CancellableMixin, SessionHandle
from perdura.abi.tool.handle_status import ResultState, SessionState
from perdura.abi.tool.specification import (
    CancellableProtocol,
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleSpec,
    SessionProtocol,
    ToolGist,
    ToolReturnKind,
    handle_method_contract,
)
from perdura.plugins.builtin.events.events import EventSubscriptionHandle
from pydantic import Field


class _Ctx:
    def __init__(self, result: object) -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, object] | None]] = []

    async def sys_call(self, op: str, args: dict[str, object] | None = None) -> object:
        self.calls.append((op, args))
        return self.result


class _Session(SessionHandle):
    session_id: str = Field(frozen=True)

    contract = HandleSpec(
        handle_type="StatusSessionHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one test session.",
        visible_prefix="test.status_session",
        resource_type="session",
        identity_fields=("session_id",),
        protocols=(
            SessionProtocol(
                close_operation="session.close",
                method=handle_method_contract(
                    "close",
                    description="Release this session.",
                    signature="async def close() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"session.close"}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
    )


class _Operation(CancellableMixin, BaseHandle):
    operation_id: str = Field(frozen=True)

    contract = HandleSpec(
        handle_type="StatusOperationHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one test operation.",
        visible_prefix="test.status_operation",
        resource_type="operation",
        identity_fields=("operation_id",),
        protocols=(
            CancellableProtocol(
                operation="operation.cancel",
                method=handle_method_contract(
                    "cancel",
                    description="Cancel this operation.",
                    signature="async def cancel() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"operation.cancel"}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
    )


@pytest.fixture(autouse=True)
def _invoker() -> Iterator[None]:
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)
    set_sandbox_ctx(None)


@pytest.mark.anyio
async def test_close_returns_closed_and_closes_the_session() -> None:
    ctx = _Ctx({"ok": True, "closed": True, "session_id": "s-1"})
    set_sandbox_ctx(ctx)
    handle = _Session(session_id="s-1")
    handle.mark_session_live()

    returned = await handle.close()

    assert returned == {"status": "closed"}
    assert handle.session is SessionState.CLOSED


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider_result", "expected_status", "expected_result_state"),
    [
        (
            {"cancelled": True, "invocation_id": "op-1"},
            "cancelled",
            ResultState.CANCELLED,
        ),
        ({"status": "cancelled", "task_id": "t-1"}, "cancelled", ResultState.CANCELLED),
        (
            {"cancelled": False, "invocation_id": "op-1"},
            "already_ended",
            ResultState.PENDING,
        ),
    ],
)
async def test_cancel_reports_whether_it_or_the_operation_ended_it(
    provider_result: object,
    expected_status: str,
    expected_result_state: ResultState,
) -> None:
    set_sandbox_ctx(_Ctx(provider_result))
    handle = _Operation(operation_id="op-1")

    returned = await handle.cancel()

    assert returned == {"status": expected_status}
    assert handle.result_state is expected_result_state


@pytest.mark.anyio
async def test_unsubscribe_returns_cancelled() -> None:
    set_sandbox_ctx(_Ctx({"subscription_id": "sub-1"}))
    handle = EventSubscriptionHandle(
        subscription_id="sub-1",
        source={"kind": "timer", "schedule": "every", "seconds": 5, "max_fires": 3},
        action={"kind": "msg", "text": "wake"},
    )

    returned = await handle.unsubscribe()

    assert returned == {"status": "cancelled"}
