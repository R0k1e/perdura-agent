"""WorkItemHandle methods mapped one-to-one to canonical Work commands."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from perdura.abi.context_observation import ContextSubscriptionObservation
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.done_when import (
    DoneWhenDeclaration,
    validate_message_condition,
)
from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.execution.work_claim import require_declared_claim
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message_transform import AgentVisibleMessageCarrier
from perdura.abi.temporal import admit_duration_seconds
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.reply_anchor import (
    is_reply_anchor_target,
    reply_anchor_message_id,
)
from perdura.abi.tool.specification import HandleProtocolKind
from perdura.plugins.builtin.work.tools.work_item_state import (
    work_item_state,
    work_item_terminal_result,
)
from pydantic import TypeAdapter

if TYPE_CHECKING:
    from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle

# The closed set the tool accepts, read from the one declaration of it rather
# than transcribed (kernel/job/work/records.py).
_CANCEL_RESULT_VALUES = frozenset(member.value for member in WorkCancellationOutcome)
_SUBSCRIPTIONS = TypeAdapter(tuple[ContextSubscriptionObservation, ...])
_JSON_VALUE = TypeAdapter(JsonValue)
_EMPTY_FILES: Final[list[str]] = []


_WAIT_TARGETS = (
    "one Handle that has a result (such as a ShellInvocationHandle), an "
    "EventSubscriptionHandle, a ReplyAnchorHandle, or a list of result Handles "
    "or of EventSubscriptionHandles"
)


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


def _wait_target_invalid(developer_text: str) -> WorkCallInvalid:
    return WorkCallInvalid(
        call="wait",
        takes=f"as its target {_WAIT_TARGETS}",
        developer_text=developer_text,
    )


def _cel_condition_without_anchor() -> WorkCallInvalid:
    return WorkCallInvalid(
        call="wait",
        takes="cel_condition only with a ReplyAnchorHandle target",
        developer_text=(
            "work_handle_tools.py:_wait_payload: cel_condition is legal only with "
            "a ReplyAnchor target"
        ),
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
    ctx = get_sandbox_ctx()
    if operation == "work.start":
        ctx.mark_work_item_started(handle.work_item_id)
    elif operation in {"work.complete", "work.cancel"}:
        ctx.mark_work_item_terminal(handle.work_item_id)
    if operation in {"work.complete", "work.cancel"}:
        rows = _SUBSCRIPTIONS.validate_python(
            _validated_result(result, operation=operation)["active_subscriptions"]
        )
        return work_item_terminal_result(handle, rows)
    return work_item_state(handle)


def _constraint_text(constraint: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"wait: the {constraint} condition must be a string.")
    return value


def _deadline_fields(timeout: object) -> JsonObject:
    """The relative deadline a wait states, as the command field the host reads.

    ``timeout`` is seconds from registration: the host resolves it against the
    clock that stamps the wait, which the sandbox's per-step clock is not.
    An absolute wall-clock wake is ``events.source.timer.at`` then wait that
    subscription.
    """

    if timeout is not None:
        return {"timeout_seconds": admit_duration_seconds(timeout, parameter="timeout")}
    return {}


def _message_wait(*, reply_to: object, cel_condition: object) -> JsonObject:
    """Build one MessageMatch from every supplied constraint.

    An empty match is the canonical any-eligible-message wait; the kernel owns
    that meaning and the registration position supplies the lower bound.
    """

    match: dict[str, JsonValue] = {}
    if reply_to is not None:
        match["reply_to"] = reply_anchor_message_id(reply_to)
    if cel_condition is not None:
        validated = validate_message_condition(
            _constraint_text("cel_condition", cel_condition)
        )
        if validated is not None:
            match["cel_condition"] = validated.model_dump(mode="json")
    return {"kind": "message", "matches": [match]}


def _awaited_operation_ids(value: object) -> list[str]:
    """Name every awaited Handle, in the order the caller wrote them.

    One Handle or a collection of Handles: a collection means every Handle in
    it, and one Handle is the length-1 case of exactly that. A string is
    rejected rather than iterated, because iterating one would silently await
    its characters.
    """

    if isinstance(value, BaseHandle):
        return [_awaited_operation_id(value)]
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise _wait_target_invalid(
            "work_handle_tools.py:_awaited_operation_ids: wait requires a "
            "Handle declaring AsyncResult, or a collection of them; "
            f"value_type={type(value).__module__}.{type(value).__qualname__}"
        )
    handles = list(value)
    if not handles:
        raise _wait_target_invalid(
            "work_handle_tools.py:_awaited_operation_ids: wait requires at "
            "least one Handle; a wait over an empty collection would be "
            "satisfied by nothing arriving"
        )
    operation_ids = [_awaited_operation_id(handle) for handle in handles]
    if len(set(operation_ids)) != len(operation_ids):
        raise _wait_target_invalid(
            "work_handle_tools.py:_awaited_operation_ids: each awaited Handle is "
            "matched by its own readiness fact, so one Handle cannot be awaited "
            f"twice in one wait; operation_ids={operation_ids!r}"
        )
    return operation_ids


def _awaited_operation_id(value: object) -> str:
    """Name one awaited Handle. What that name matches is the kernel's to decide."""

    if not isinstance(value, BaseHandle):
        raise _wait_target_invalid(
            "work_handle_tools.py:_awaited_operation_id: wait requires a Handle "
            "declaring AsyncResult; "
            f"value_type={type(value).__module__}.{type(value).__qualname__}"
        )
    protocol_kinds = frozenset(protocol.kind for protocol in value.contract.protocols)
    if HandleProtocolKind.ASYNC_RESULT not in protocol_kinds:
        raise _wait_target_invalid(
            "work_handle_tools.py:_awaited_operation_id: wait requires a Handle "
            "declaring AsyncResult; "
            f"handle_type={value.contract.handle_type!r} "
            f"protocols={sorted(kind.value for kind in protocol_kinds)!r}"
        )
    operation_id = getattr(value, "operation_id", None)
    if not isinstance(operation_id, str) or not operation_id:
        raise _wait_target_invalid(
            "work_handle_tools.py:_awaited_operation_id: AsyncResult wait identity "
            "requires one non-empty operation_id; "
            f"handle_type={value.contract.handle_type!r} "
            f"operation_id={operation_id!r}"
        )
    return operation_id


def _awaited_subscription_ids(value: object) -> list[str]:
    """Name Event subscription Handles, preserving caller order."""

    handles = (
        [value]
        if isinstance(value, BaseHandle)
        else list(value)
        if isinstance(value, Iterable) and not isinstance(value, str | bytes)
        else []
    )
    if not handles:
        raise _wait_target_invalid(
            "work_handle_tools.py:_awaited_subscription_ids: wait requires at "
            "least one EventSubscriptionHandle"
        )
    subscription_ids: list[str] = []
    for handle in handles:
        if not isinstance(handle, BaseHandle) or tuple(
            handle.contract.identity_fields
        ) != ("subscription_id",):
            raise _wait_target_invalid(
                "work_handle_tools.py:_awaited_subscription_ids: wait requires "
                "EventSubscriptionHandle values"
            )
        subscription_id = handle.identity_data().get("subscription_id")
        if not isinstance(subscription_id, str) or not subscription_id:
            raise _wait_target_invalid(
                "work_handle_tools.py:_awaited_subscription_ids: Handle has no "
                "non-empty subscription_id"
            )
        subscription_ids.append(subscription_id)
    if len(set(subscription_ids)) != len(subscription_ids):
        raise _wait_target_invalid(
            "work_handle_tools.py:_awaited_subscription_ids: each awaited "
            "subscription must be unique"
        )
    return subscription_ids


def _one_target_kind(value: object) -> str:
    """Classify one wait target: operation, subscription, reply_anchor, or other."""

    if isinstance(value, BaseHandle):
        protocol_kinds = frozenset(
            protocol.kind for protocol in value.contract.protocols
        )
        if HandleProtocolKind.ASYNC_RESULT in protocol_kinds:
            return "operation"
        if tuple(value.contract.identity_fields) == ("subscription_id",):
            return "subscription"
        if is_reply_anchor_target(value):
            return "reply_anchor"
        return "other"
    if is_reply_anchor_target(value):
        return "reply_anchor"
    return "other"


def _handle_collection_kind(value: object) -> str:
    """Classify a single target or a homogeneous Handle collection.

    A single non-collection value that is not AsyncResult, EventSubscription,
    or ReplyAnchor stays ``other`` so ``reply_anchor_message_id`` names it.
    Mailbox items, mappings, and Handles are never iterated as collections.
    """

    single_kind = _one_target_kind(value)
    if single_kind != "other":
        return single_kind
    if (
        isinstance(value, BaseHandle)
        or isinstance(value, AgentVisibleMessageCarrier)
        or isinstance(value, Mapping)
        or isinstance(value, str | bytes)
        or not isinstance(value, Iterable)
    ):
        return "other"
    handles = list(value)
    if not handles:
        raise _wait_target_invalid(
            "work_handle_tools.py:_handle_collection_kind: wait requires at "
            "least one Handle; a wait over an empty collection would be "
            "satisfied by nothing arriving"
        )
    kinds = {_one_target_kind(handle) for handle in handles}
    if "reply_anchor" in kinds:
        raise _wait_target_invalid(
            "work_handle_tools.py:_handle_collection_kind: ReplyAnchor "
            "collections are refused; wait one ReplyAnchorHandle at a time"
        )
    if len(kinds) != 1 or "other" in kinds:
        raise _wait_target_invalid(
            "work_handle_tools.py:_handle_collection_kind: a wait collection "
            "must contain only AsyncResult Handles or only "
            "EventSubscriptionHandles; mixed kinds are refused"
        )
    return next(iter(kinds))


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


class start(HandleTool):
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


class complete(HandleTool):
    async def __call__(
        self, *, files: list[str] = _EMPTY_FILES, title: str | None = None
    ) -> JsonObject:
        handle = _handle(self)
        ctx = get_sandbox_ctx()
        sources = (
            [os.path.abspath(path) for path in files]
            if ctx.execution_mode == "code"
            else files
        )
        result = await ctx.sys_call(
            "work.complete", handle._command_payload(files=sources, title=title)
        )
        return _finalize(handle, result, operation="work.complete")

    @staticmethod
    def build_handle_method_data(
        handle: WorkItemHandle,
        parsed_args: JsonObject,
    ) -> JsonObject:
        return handle._command_payload(
            files=parsed_args.get("files", []), title=parsed_args.get("title")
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


def _wait_payload(
    handle: _WorkHandle,
    *,
    target: object,
    cel_condition: object,
    timeout: object,
) -> JsonObject:
    """Dispatch one wait by protocol onto work.register_wait."""

    deadline = _deadline_fields(timeout)
    if target is not None:
        collection_kind = _handle_collection_kind(target)
        if collection_kind == "operation":
            if cel_condition is not None:
                raise _cel_condition_without_anchor()
            return handle._command_payload(
                awaited_operation_ids=_awaited_operation_ids(target),
                **deadline,
            )
        if collection_kind == "subscription":
            if cel_condition is not None:
                raise _cel_condition_without_anchor()
            return handle._command_payload(
                awaited_subscription_ids=_awaited_subscription_ids(target),
                **deadline,
            )
        if (
            not isinstance(target, AgentVisibleMessageCarrier)
            and _one_target_kind(target) != "reply_anchor"
        ):
            raise _wait_target_invalid(
                "work_handle_tools.py:_wait_payload: the target is no wait "
                f"target; value_type={type(target).__name__!r}"
            )
        message_wait = _message_wait(reply_to=target, cel_condition=cel_condition)
        return handle._command_payload(wait=message_wait, **deadline)
    if cel_condition is not None:
        raise _cel_condition_without_anchor()
    if deadline:
        return handle._command_payload(**deadline)
    raise WorkCallInvalid(
        call="wait",
        takes=f"a target, a timeout, or both; a target is {_WAIT_TARGETS}",
        developer_text=(
            "work_handle_tools.py:_wait_payload: wait requires a target or timeout"
        ),
    )


class wait(HandleTool):
    async def __call__(
        self,
        target: object | None = None,
        *,
        timeout: float | None = None,
        cel_condition: str | None = None,
    ) -> JsonObject:
        handle = _handle(self)
        payload = _wait_payload(
            handle,
            target=target,
            cel_condition=cel_condition,
            timeout=timeout,
        )
        result = await get_sandbox_ctx().sys_call("work.register_wait", payload)
        return _finalize(handle, result, operation="work.register_wait")

    @staticmethod
    def build_handle_method_data(
        handle: WorkItemHandle,
        parsed_args: JsonObject,
    ) -> JsonObject:
        return _wait_payload(
            handle,
            target=parsed_args.get("target"),
            cel_condition=parsed_args.get("cel_condition"),
            timeout=parsed_args.get("timeout"),
        )

    @staticmethod
    def validate_handle_method_result(result: object) -> dict[str, object]:
        return _validated_result(result, operation="work.register_wait")

    @staticmethod
    def finalize_handle_method_result(
        handle: WorkItemHandle,
        result: object,
    ) -> JsonObject:
        return _finalize(handle, result, operation="work.register_wait")


class withdraw(HandleTool):
    async def __call__(self) -> JsonObject:
        handle = _handle(self)
        result = await get_sandbox_ctx().sys_call(
            "work.withdraw_wait", handle._command_payload()
        )
        return _finalize(handle, result, operation="work.withdraw_wait")

    @staticmethod
    def build_handle_method_data(
        handle: WorkItemHandle,
        parsed_args: JsonObject,
    ) -> JsonObject:
        # Takes no argument: a withdrawal names no resolution Message,
        # because it asserts nothing about the world.
        return handle._command_payload()

    @staticmethod
    def validate_handle_method_result(result: object) -> dict[str, object]:
        return _validated_result(result, operation="work.withdraw_wait")

    @staticmethod
    def finalize_handle_method_result(
        handle: WorkItemHandle,
        result: object,
    ) -> JsonObject:
        return _finalize(handle, result, operation="work.withdraw_wait")


__all__ = [
    "cancel",
    "complete",
    "start",
    "update",
    "wait",
]
