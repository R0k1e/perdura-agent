"""Durable Agent Handle for a Host-owned Playwright wait."""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.async_result import read_async_result
from perdura.abi.tool.availability import WORKERS_ONLY
from perdura.abi.tool.definition import ToolCallOutcome, ToolReturnKind
from perdura.abi.tool.gist import digest_outcome, gist_of, shape_digest
from perdura.abi.tool.handle import BaseHandle, HandleTool, ResultCapability
from perdura.abi.tool.handle_ready import BrowserWaitKind, HandleIdentityKind
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleSpec,
    ToolEffect,
    ToolGist,
    handle_method_contract,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue


class BrowserWaitResult(BaseModel):
    """What one settled browser wait committed, as ``get()`` returns it.

    ``value`` is always present: the truthy JSON a page condition's expression
    returned, and null for every other wait kind. ``held_at_start`` is always
    present too: whether a condition wait's condition already held when the
    wait started, and null for an event wait, which waits for no condition.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    wait_kind: BrowserWaitKind
    value: JsonValue
    held_at_start: bool | None


@builtin_handle
class BrowserWaitHandle(ResultCapability, BaseHandle):
    """A browser event, DOM-state, or JavaScript condition wait completed by the Host."""

    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.BROWSER_WAIT,
        availability=WORKERS_ONLY,
        handle_type="BrowserWaitHandle",
        tier=HandleDisclosureTier.CHAIN,
        description=(
            "A durable Playwright Page event, Locator DOM-state, or JavaScript "
            "condition wait, returned at once while the wait runs on the Host. "
            "It runs until its condition holds, its timeout passes (Playwright's "
            "30000 ms unless you named one in milliseconds; timeout=0 for no "
            "limit), or its page closes. Its outcome arrives in the Mailbox as "
            "this Handle's result whether or not you kept the Handle: the "
            "result, with a large value as its size and shape, or the failure. "
            "the get method returns the result; a page condition wait's carries value, "
            "the truthy JSON its "
            "expression returned, and every condition wait's says in "
            "held_at_start whether the condition already held when the wait "
            "started. No "
            "callback or live Playwright object crosses the Agent boundary."
        ),
        visible_prefix="browser.wait",
        resource_type="browser_wait",
        identity_fields=("operation_id", "wait_id"),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        protocols=(
            AsyncResultProtocol(
                method=handle_method_contract(
                    "get",
                    description=(
                        "Return this browser wait's result once the wait has ended. "
                        "Its handle.ready states the same result, or the size "
                        "and shape of a large value; a pending Handle is not "
                        "polled."
                    ),
                    signature="async def get() -> BrowserWaitResultDict",
                    executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.DIGEST,
                    kernel_ops=frozenset({"operation.result.read"}),
                    effect=ToolEffect.OBSERVE,
                    result_authority=MessageAuthority.EXTERNAL,
                ),
                result_authority=MessageAuthority.EXTERNAL,
            ),
        ),
    )

    operation_id: OperationId = Field(frozen=True)
    wait_id: str = Field(min_length=1, frozen=True)
    browser_id: str = Field(default="", frozen=True)
    page_id: str = Field(default="", frozen=True)
    wait_kind: str = Field(default="", frozen=True)
    event: str = Field(default="", frozen=True)
    wait_state: str = Field(default="", frozen=True)

    @classmethod
    def result_value(cls, committed: object) -> dict[str, object]:
        return BrowserWaitResult.model_validate(committed).model_dump(mode="json")

    @classmethod
    def result_digest(cls, value: object) -> object:
        """``{wait_kind, held_at_start, value}`` with the waited value as its shape."""

        result = BrowserWaitResult.model_validate(value)
        return {
            "wait_kind": result.wait_kind,
            "held_at_start": result.held_at_start,
            "value": gist_of(result.value, shape_digest),
        }

    class get(HandleTool):
        async def __call__(self) -> ToolCallOutcome[dict[str, object]]:
            handle = self._handle
            if not isinstance(handle, BrowserWaitHandle):
                raise TypeError("BrowserWaitHandle.get called on wrong handle type")
            return digest_outcome(
                BrowserWaitHandle.result_value(
                    await read_async_result(
                        handle, operation_id=str(handle.operation_id)
                    )
                ),
                BrowserWaitHandle.result_digest,
            )


__all__ = ["BrowserWaitHandle", "BrowserWaitResult"]
