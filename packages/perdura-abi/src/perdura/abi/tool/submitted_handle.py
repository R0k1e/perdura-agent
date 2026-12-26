"""Calling submits: the Handle a call to work with an end returns at once.

A callable whose contract returns ``ToolReturnKind.ASYNC_HANDLE`` starts work
that ends. One declared with ``await`` gives its Handle once the submission
committed. Calling any other behaves like ``asyncio.create_task``: the submission
is scheduled at once as a task of the calling code's scope, and the call returns a
``SubmittedHandle`` without ``await``. Awaiting that object waits for the
work's terminal result; its methods wait for the submission to commit and then
call the Handle. ``state`` and ``cancel`` do not wait for a person: while one
decides on the call, and after its code ended before that, they read and end
its Operation. Cancelling a coroutine that awaits the object ends only that wait.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Generator
from contextvars import Context, ContextVar, copy_context
from inspect import isawaitable

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.execution.syscall import OperationFailure
from perdura.abi.execution.syscall_wait import AUTHORIZATION_WAIT_LEFT_OPEN
from perdura.abi.json import validate_json_object_projection
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.handle_status import ReferenceState
from perdura.abi.tool.specification import ToolReturnKind
from pydantic import BaseModel

SUBMITTING_RETURN_KIND = ToolReturnKind.ASYNC_HANDLE

CURRENT_SUBMISSIONS: ContextVar[list[SubmittedHandle] | None] = ContextVar(
    "perdura_current_submissions", default=None
)
"""The submissions made by the running code's scope, when it tracks them."""


class Submission:
    """The calls one submission makes, and the one a person was asked about."""

    __slots__ = ("asked", "operation_id")

    def __init__(self) -> None:
        self.asked = asyncio.Event()
        self.operation_id: str | None = None

    def asks_a_person(self, operation_id: str) -> None:
        self.operation_id = operation_id
        self.asked.set()


_SUBMISSION: ContextVar[Submission | None] = ContextVar(
    "perdura_submission", default=None
)


def current_submission() -> Submission | None:
    """The submission the running task belongs to, if any."""

    return _SUBMISSION.get()


def submits_in(context: Context | None) -> bool:
    """Whether a task started in this context, or here, belongs to a submission."""

    found = _SUBMISSION.get() if context is None else context.get(_SUBMISSION)
    return found is not None


def submits_on_call(return_kind: str, signature: str) -> bool:
    """Whether a callable declared like this submits when called, not awaited."""

    return return_kind == SUBMITTING_RETURN_KIND.value and not signature.startswith(
        ("await ", "async def ")
    )


class SubmittedHandle:
    """The Handle of submitted work, before and after its submission commits."""

    __slots__ = ("_asking", "_handle_type", "_left", "_observed", "_submission")

    def __init__(
        self,
        submission: asyncio.Task[object] | None,
        *,
        handle_type: str,
        asking: Submission | None = None,
        left: OperationFailure | None = None,
    ) -> None:
        # A later process has no task, only how the submission was left.
        self._submission = submission
        self._left = left
        self._asking = Submission() if asking is None else asking
        self._handle_type = handle_type
        self._observed = False

    @property
    def submitted(self) -> bool:
        """Whether the submission has committed and the Handle exists."""

        return (
            self._submission is not None
            and self._submission.done()
            and not self._submission.cancelled()
            and self._submission.exception() is None
        )

    @property
    def waits_for_approval(self) -> bool:
        """Whether the code ended first and an approval continues the call."""

        return self._left_open() is not None

    def _left_open(self) -> OperationFailure | None:
        """How a call reads whose code ended before a person decided on it."""

        if self._submission is None:
            return self._left
        if not self._submission.done() or self._submission.cancelled():
            return None
        failure = self._submission.exception()
        return (
            failure
            if isinstance(failure, OperationFailure)
            and failure.error.code == AUTHORIZATION_WAIT_LEFT_OPEN
            else None
        )

    async def handle(self) -> object:
        """The committed Handle; waits for the submission without cancelling it."""

        self._observed = True
        if self._submission is None:
            if self._left is None:
                raise RuntimeError(f"{self._handle_type} was not submitted")
            raise self._left
        return await asyncio.shield(self._submission)

    async def _asked_operation(self) -> str | None:
        """The Operation a person was asked about, once that is known.

        None when the Handle itself answers, or when nobody was asked.
        """

        self._observed = True
        if (left := self._left_open()) is not None:
            details = validate_json_object_projection(
                left.error.details, location="SubmittedHandle.asked"
            )
            return str(details["operation_id"])
        if self._submission is None:
            return None
        if not self._submission.done():
            asked = asyncio.ensure_future(self._asking.asked.wait())
            try:
                await asyncio.wait(
                    {self._submission, asked}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                asked.cancel()
        return None if self.submitted else self._asking.operation_id

    async def _state(self) -> object:
        operation_id = await self._asked_operation()
        if operation_id is None:
            return await self._of_handle("state")
        operation = await get_sandbox_ctx().sys_call(
            OperationOperation.STATE_READ.value, {"operation_id": operation_id}
        )
        return {
            "reference": ReferenceState.PRESENT.value,
            **validate_json_object_projection(
                operation, location="SubmittedHandle.state"
            ),
        }

    async def _cancel(self) -> object:
        operation_id = await self._asked_operation()
        if operation_id is None:
            return await self._of_handle("cancel")
        ended = validate_json_object_projection(
            await get_sandbox_ctx().sys_call(
                OperationOperation.CANCEL.value, {"operation_id": operation_id}
            ),
            location="SubmittedHandle.cancel",
        )
        if ended.get("cancelled") is True:
            return control_status(ControlState.CANCELLED)
        if self._submission is not None and not self._submission.done():
            # It was allowed at this moment and is about to give its Handle.
            return await self._of_handle("cancel")
        return control_status(ControlState.ALREADY_ENDED)

    async def _of_handle(self, name: str, *args: object, **kwargs: object) -> object:
        member = getattr(await self.handle(), name)
        value = member(*args, **kwargs) if callable(member) else member
        return await value if isawaitable(value) else value

    def unobserved_failure(self) -> BaseException | None:
        """The submission's failure when no code has looked at this Handle."""

        if self._observed or self._submission is None or not self._submission.done():
            return None
        if self._submission.cancelled() or self.waits_for_approval:
            return None
        return self._submission.exception()

    def resolved(self) -> object:
        """The committed Handle; only valid once the submission has ended."""

        self._observed = True
        if self._submission is None:
            raise RuntimeError(f"{self._handle_type} was not submitted")
        return self._submission.result()

    def __await__(self) -> Generator[object, None, object]:
        return self._terminal().__await__()

    async def _terminal(self) -> object:
        handle = await self.handle()
        if not isawaitable(handle):
            raise TypeError(f"{self._handle_type} has no result to await")
        return await handle

    def __getattr__(self, name: str) -> object:
        if name.startswith("_"):
            raise AttributeError(name)
        if self.submitted:
            return getattr(self.resolved(), name)

        if not _declares_method(self._handle_type, name):
            raise AttributeError(
                f"{self._handle_type}.{name} exists once the call is submitted; "
                "await one of its methods, such as state(), first"
            )

        if name == "state":
            return self._state
        if name == "cancel":
            return self._cancel

        async def after_submission(*args: object, **kwargs: object) -> object:
            return await self._of_handle(name, *args, **kwargs)

        after_submission.__name__ = name
        after_submission.__qualname__ = f"{self._handle_type}.{name}"
        return after_submission

    def __reduce_ex__(self, protocol: object) -> str | tuple[object, ...]:
        if self.submitted:
            return _resolved_value, (self.resolved(),)
        if (left := self._left_open()) is not None:
            return _left_with_a_person, (self._handle_type, left)
        if (
            self._submission is None
            or not self._submission.done()
            or self._submission.cancelled()
        ):
            raise TypeError(f"{self._handle_type} was not submitted")
        failure = self._submission.exception()
        return _resolved_value, (failure,)

    def __repr__(self) -> str:
        if self.submitted:
            return repr(self.resolved())
        if self.waits_for_approval:
            return f"<{self._handle_type} waits for an approval>"
        if self._submission is None or self._submission.done():
            return f"<{self._handle_type} submission failed>"
        return f"<{self._handle_type} submitting>"


_LOAD_DECLARED: Callable[[str], type[BaseModel] | None] | None = None


def bind_declared_handle_loader(
    load: Callable[[str], type[BaseModel] | None] | None,
) -> None:
    """Set how this process loads a declared Handle class. Bootstrap calls it."""

    global _LOAD_DECLARED
    _LOAD_DECLARED = load


def declared_handle_class(handle_type: str) -> type[BaseModel] | None:
    """The Handle class declaring ``handle_type``: a loaded one, else loaded now."""

    # Every Handle type is a pydantic model declaring a Handle contract.
    pending: list[type[BaseModel]] = [BaseModel]
    while pending:
        candidate = pending.pop()
        if candidate.__name__ == handle_type and hasattr(candidate, "contract"):
            return candidate
        pending.extend(candidate.__subclasses__())
    return None if _LOAD_DECLARED is None else _LOAD_DECLARED(handle_type)


def _declares_method(handle_type: str, name: str) -> bool:
    """Whether the Handle type has ``name`` as a callable member."""

    handle_class = declared_handle_class(handle_type)
    if handle_class is None:
        return True
    member = getattr(handle_class, name, None)
    return callable(member) and not isinstance(member, type(handle_class))


def _resolved_value(value: object) -> object:
    return value


def _left_with_a_person(handle_type: str, left: OperationFailure) -> SubmittedHandle:
    return SubmittedHandle(None, handle_type=handle_type, left=left)


def submit_call(
    call: Callable[[], Coroutine[object, object, object]], *, handle_type: str
) -> SubmittedHandle:
    """Schedule one submission in the running code's scope and return its Handle."""

    loop = asyncio.get_running_loop()
    context = copy_context()
    asking = Submission()
    context.run(_SUBMISSION.set, asking)
    submitted = SubmittedHandle(
        loop.create_task(
            call(), name=f"perdura-submission:{handle_type}", context=context
        ),
        handle_type=handle_type,
        asking=asking,
    )
    tracked = CURRENT_SUBMISSIONS.get()
    if tracked is not None:
        tracked.append(submitted)
    return submitted


def submitting_or_awaitable(
    call: Callable[[], Coroutine[object, object, object]],
    *,
    return_kind: str,
    signature: str,
    handle_type: str,
) -> Awaitable[object] | SubmittedHandle:
    """A call's result: the submitted Handle for work with an end, else the coroutine.

    Without a running event loop nothing can be scheduled, so the call stays a
    coroutine for whichever loop later awaits it.
    """

    if submits_on_call(return_kind, signature) and _loop_running():
        return submit_call(call, handle_type=handle_type)
    return call()


def _loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


async def resolve_submitted(value: object) -> object:
    """A call argument with a submitted Handle replaced by its committed Handle."""

    if isinstance(value, SubmittedHandle):
        return await value.handle()
    if isinstance(value, list | tuple) and any(
        isinstance(item, SubmittedHandle) for item in value
    ):
        items = [await resolve_submitted(item) for item in value]
        return items if isinstance(value, list) else tuple(items)
    return value


__all__ = [
    "CURRENT_SUBMISSIONS",
    "SUBMITTING_RETURN_KIND",
    "Submission",
    "SubmittedHandle",
    "bind_declared_handle_loader",
    "current_submission",
    "declared_handle_class",
    "resolve_submitted",
    "submit_call",
    "submits_in",
    "submits_on_call",
    "submitting_or_awaitable",
]
