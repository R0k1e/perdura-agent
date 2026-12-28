"""WorkItemHandle methods mapped one-to-one to canonical Work commands."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from perdura.abi.context_observation import ContextSubscriptionObservation
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.done_when import (
    DoneWhenDeclaration,
)
from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.execution.work_claim import require_declared_claim
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.object_reference import waited_identity
from perdura.plugins.builtin.work.tools.work_item_state import (
    work_item_state,
    work_item_terminal_result,
)
from pydantic import TypeAdapter
from pydantic_core import PydanticSerializationError, to_jsonable_python

if TYPE_CHECKING:
    from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle

# The closed set the tool accepts, read from the one declaration of it rather
# than transcribed (kernel/job/work/records.py).
_CANCEL_RESULT_VALUES = frozenset(member.value for member in WorkCancellationOutcome)
_SUBSCRIPTIONS = TypeAdapter(tuple[ContextSubscriptionObservation, ...])
_JSON_OBJECT = TypeAdapter(JsonObject)
_JSON_VALUE = TypeAdapter(JsonValue)
_EMPTY_FILES: Final[list[str]] = []


class WorkCallInvalid(ValueError):
    """A WorkItemHandle method was given an argument its call does not take.

    Expected: the Agent is told what the call takes and that nothing changed.
    The developer text keeps the location and the values for the log.
    """

    def __init__(self, *, call: str, takes: str, developer_text: str) -> None:
        self.call = call
        self.takes = takes
        super().__init__(developer_text)

    @property
    def agent_sentence(self) -> str:
        return (
            f"WorkItemHandle.{self.call} takes {self.takes}; nothing changed. "
            "See man('work')."
        )


@runtime_checkable
class _WorkHandle(Protocol):
    work_item_id: str

    def _command_payload(self, **fields: object) -> JsonObject: ...

    def _apply_work_item(self, result: object, *, operation: str) -> None: ...


def _normalize_done_when_argument(
    value: JsonValue,
) -> list[object]:
    """Narrow one JSON command value to the public done_when list.

    Live update replaces the whole sentence. A mapping is not a sentence;
    historical mapping decode belongs on persisted facts, not here.
    """

    if isinstance(value, str):
        return [value]
    if isinstance(value, list | tuple):
        return list(value)
    raise WorkCallInvalid(
        call="update",
        takes="done_when as a natural-language sentence",
        developer_text=(
            "WorkItemHandle.update: done_when must be a natural-language sentence"
        ),
    )


def _handle(tool: HandleTool) -> _WorkHandle:
    handle = tool._handle
    if not isinstance(handle, _WorkHandle):
        raise TypeError(
            "WorkItem handle method requires WorkItemHandle; "
            f"handle_type={type(handle).__name__!r}"
        )
    return handle


def _validated_result(result: object, *, operation: str) -> dict[str, object]:
    if not isinstance(result, dict):
        raise RuntimeError(
            f"{operation}: expected a WorkItem view mapping; "
            f"value_type={type(result).__name__!r}"
        )
    return {str(key): value for key, value in result.items()}


def _finalize(handle: _WorkHandle, result: object, *, operation: str) -> JsonObject:
    """Apply one kernel result to the handle, and return the item's after-state."""

    if not isinstance(handle, BaseHandle):
        raise TypeError(
            "work_handle_tools._finalize: a WorkItem handle must be a BaseHandle; "
            f"handle_type={type(handle).__name__!r}"
        )
    handle._apply_work_item(result, operation=operation)
    if operation in {"work.complete", "work.cancel"}:
        view = _validated_result(result, operation=operation)
        rows = _SUBSCRIPTIONS.validate_python(view["active_subscriptions"])
        still_open = view.get("still_open")
        return work_item_terminal_result(
            handle,
            rows,
            still_open=None
            if still_open is None
            else _JSON_OBJECT.validate_python(still_open),
        )
    return work_item_state(handle)


def _cancel_payload(
    handle: _WorkHandle,
    *,
    result: object,
    note: object,
) -> JsonObject:
    """The one payload a cancel submits, from the call's own two arguments.

    This is argument *shape* only: a value the tool cannot accept is a binding
    failure naming the real signature, exactly as an out-of-set
    ``WorkItemHandle.cancel`` already is, so the Agent is shown the closed
    set rather than handed a kernel command refusal. What a valid cancel *is*
    -- a ``failed`` cancel owes the Agent's account of the attempt, and its
    bound -- is ``decide_cancel_work_item``'s rule and is deliberately not
    restated here.

    Both routes into this tool build their payload here: the declared call's
    ``__call__`` and the static route's ``build_handle_method_data``, which is
    the one that actually runs when the Agent's code calls the method
    (``perdura.abi.tool.handle``'s ``_registered_or_declared_call``).
    """

    if isinstance(result, WorkCancellationOutcome):
        outcome = result
    elif isinstance(result, str) and result in _CANCEL_RESULT_VALUES:
        outcome = WorkCancellationOutcome(result)
    else:
        raise TypeError(
            "WorkItemHandle.cancel: result must be one of "
            f"{sorted(_CANCEL_RESULT_VALUES)!r}; got {result!r}"
        )
    if note is not None and not isinstance(note, str):
        raise TypeError("WorkItemHandle.cancel: note must be a string or None.")
    fields: dict[str, object] = {"result": outcome.value}
    if note is not None:
        fields["note"] = note
    return handle._command_payload(**fields)


class reopen(HandleTool):
    async def __call__(self) -> JsonObject:
        handle = _handle(self)
        result = await get_sandbox_ctx().sys_call(
            "work.start", handle._command_payload()
        )
        return _finalize(handle, result, operation="work.start")

    @staticmethod
    def build_handle_method_data(
        handle: WorkItemHandle,
        _parsed_args: JsonObject,
    ) -> JsonObject:
        return handle._command_payload()

    @staticmethod
    def validate_handle_method_result(result: object) -> dict[str, object]:
        return _validated_result(result, operation="work.start")

    @staticmethod
    def finalize_handle_method_result(
        handle: WorkItemHandle,
        result: object,
    ) -> JsonObject:
        return _finalize(handle, result, operation="work.start")


# The default of complete(result=...): nothing returned, unlike result=None.
_NO_RESULT = object()


def _complete_payload(
    handle: _WorkHandle, *, result: object, files: object, title: object
) -> JsonObject:
    fields: dict[str, object] = {"files": files, "title": title}
    if result is not _NO_RESULT:
        try:
            fields["result"] = {"value": to_jsonable_python(result)}
        except PydanticSerializationError as error:
            raise WorkCallInvalid(
                call="complete",
                takes="result= takes a JSON value, a pydantic model or a dataclass",
                developer_text=str(error),
            ) from None
    return handle._command_payload(**fields)


class complete(HandleTool):
    async def __call__(
        self,
        *,
        result: object = _NO_RESULT,
        files: list[str] = _EMPTY_FILES,
        title: str | None = None,
    ) -> JsonObject:
        handle = _handle(self)
        ctx = get_sandbox_ctx()
        sources = [os.path.abspath(path) for path in files]
        view = await ctx.sys_call(
            "work.complete",
            _complete_payload(handle, result=result, files=sources, title=title),
        )
        return _finalize(handle, view, operation="work.complete")

    @staticmethod
    def build_handle_method_data(
        handle: WorkItemHandle,
        parsed_args: JsonObject,
    ) -> JsonObject:
        return _complete_payload(
            handle,
            result=parsed_args.get("result", _NO_RESULT),
            files=parsed_args.get("files", []),
            title=parsed_args.get("title"),
        )

    @staticmethod
    def validate_handle_method_result(result: object) -> dict[str, object]:
        return _validated_result(result, operation="work.complete")

    @staticmethod
    def finalize_handle_method_result(
        handle: WorkItemHandle,
        result: object,
    ) -> JsonObject:
        return _finalize(handle, result, operation="work.complete")


class update(HandleTool):
    async def __call__(
        self,
        *,
        goal: str | None = None,
        done_when: str | list[str] | None = None,
        waiting_for: object | None = None,
        progress: str | None = None,
    ) -> JsonObject:
        handle = _handle(self)
        claim = (
            require_declared_claim(
                done_when, declared_by=DoneWhenDeclaration.WORK_UPDATE
            )
            if done_when is not None
            else None
        )
        payload = handle._command_payload(
            **({"goal": goal} if goal is not None else {}),
            **({"done_when": list(claim)} if claim is not None else {}),
            **(
                {"waiting_for": waited_identity(waiting_for)}
                if waiting_for is not None
                else {}
            ),
            **({"progress": progress} if progress is not None else {}),
        )
        result = await get_sandbox_ctx().sys_call("work.update", payload)
        return _finalize(handle, result, operation="work.update")

    @staticmethod
    def build_handle_method_data(
        handle: WorkItemHandle, parsed_args: JsonObject
    ) -> JsonObject:
        payload: dict[str, object] = {}
        if "goal" in parsed_args:
            payload["goal"] = parsed_args["goal"]
        if parsed_args.get("waiting_for") is not None:
            payload["waiting_for"] = waited_identity(parsed_args["waiting_for"])
        if parsed_args.get("progress") is not None:
            payload["progress"] = parsed_args["progress"]
        if "done_when" in parsed_args:
            validated_done_when = _normalize_done_when_argument(
                parsed_args["done_when"]
            )
            payload["done_when"] = list(
                require_declared_claim(
                    validated_done_when, declared_by=DoneWhenDeclaration.WORK_UPDATE
                )
            )
        return handle._command_payload(**payload)

    @staticmethod
    def validate_handle_method_result(result: object) -> dict[str, object]:
        return _validated_result(result, operation="work.update")

    @staticmethod
    def finalize_handle_method_result(
        handle: WorkItemHandle, result: object
    ) -> JsonObject:
        return _finalize(handle, result, operation="work.update")


class cancel(HandleTool):
    async def __call__(
        self,
        result: WorkCancellationOutcome = WorkCancellationOutcome.ABANDONED,
        note: str | None = None,
    ) -> JsonObject:
        handle = _handle(self)
        payload = _cancel_payload(handle, result=result, note=note)
        view = await get_sandbox_ctx().sys_call("work.cancel", payload)
        return _finalize(handle, view, operation="work.cancel")

    @staticmethod
    def build_handle_method_data(
        handle: WorkItemHandle,
        parsed_args: JsonObject,
    ) -> JsonObject:
        return _cancel_payload(
            handle,
            result=parsed_args.get("result", WorkCancellationOutcome.ABANDONED),
            note=parsed_args.get("note"),
        )

    @staticmethod
    def validate_handle_method_result(result: object) -> dict[str, object]:
        return _validated_result(result, operation="work.cancel")

    @staticmethod
    def finalize_handle_method_result(
        handle: WorkItemHandle,
        result: object,
    ) -> JsonObject:
        return _finalize(handle, result, operation="work.cancel")


__all__ = [
    "cancel",
    "complete",
    "reopen",
    "update",
]
