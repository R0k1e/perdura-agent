"""Calling submits: the Handle a call to work with an end returns at once.

A callable whose contract returns ``ToolReturnKind.ASYNC_HANDLE`` starts work
that ends. Calling it behaves like ``asyncio.create_task``: the submission is
scheduled at once as a task of the calling code's scope, and the call returns a
``SubmittedHandle`` without ``await``. Awaiting that object waits for the
work's terminal result; its methods (``state``, ``cancel``, ...) wait for the
submission to commit and then call the Handle. Cancelling a coroutine that
awaits it ends only that wait.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Generator
from contextvars import Context, ContextVar, copy_context
from inspect import isawaitable

from perdura.abi.execution.syscall import OperationFailure
from perdura.abi.execution.syscall_wait import AUTHORIZATION_WAIT_LEFT_OPEN
from perdura.abi.tool.specification import ToolReturnKind
from pydantic import BaseModel

SUBMITTING_RETURN_KIND = ToolReturnKind.ASYNC_HANDLE

CURRENT_SUBMISSIONS: ContextVar[list[SubmittedHandle] | None] = ContextVar(
    "perdura_current_submissions", default=None
)
"""The submissions made by the running code's scope, when it tracks them."""

_SUBMITTING: ContextVar[bool] = ContextVar("perdura_submitting", default=False)


def submits_in(context: Context | None) -> bool:
    """Whether a task started in this context, or here, belongs to a submission."""

    return _SUBMITTING.get() if context is None else context.get(_SUBMITTING, False)


def submits_on_call(return_kind: str) -> bool:
    """Whether a callable with this declared return kind submits when called."""

    return return_kind == SUBMITTING_RETURN_KIND.value


class SubmittedHandle:
    """The Handle of submitted work, before and after its submission commits."""

    __slots__ = ("_handle_type", "_observed", "_submission")

    def __init__(self, submission: asyncio.Task[object], *, handle_type: str) -> None:
        self._submission = submission
        self._handle_type = handle_type
        self._observed = False

    @property
    def submitted(self) -> bool:
        """Whether the submission has committed and the Handle exists."""

        return (
            self._submission.done()
            and not self._submission.cancelled()
            and self._submission.exception() is None
        )

    @property
    def waits_for_approval(self) -> bool:
        """Whether the code ended first and an approval continues the call."""

        if not self._submission.done() or self._submission.cancelled():
            return False
        failure = self._submission.exception()
        return (
            isinstance(failure, OperationFailure)
            and failure.error.code == AUTHORIZATION_WAIT_LEFT_OPEN
        )

    async def handle(self) -> object:
        """The committed Handle; waits for the submission without cancelling it."""

        self._observed = True
        return await asyncio.shield(self._submission)

    def unobserved_failure(self) -> BaseException | None:
        """The submission's failure when no code has looked at this Handle."""

        if self._observed or not self._submission.done():
            return None
        if self._submission.cancelled() or self.waits_for_approval:
            return None
        return self._submission.exception()

    def resolved(self) -> object:
        """The committed Handle; only valid once the submission has ended."""

        self._observed = True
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
            self._observed = True
            return getattr(self._submission.result(), name)

        if not _declares_method(self._handle_type, name):
            raise AttributeError(
                f"{self._handle_type}.{name} exists once the call is submitted; "
                "await one of its methods, such as state(), first"
            )

        async def after_submission(*args: object, **kwargs: object) -> object:
            member = getattr(await self.handle(), name)
            value = member(*args, **kwargs) if callable(member) else member
            return await value if isawaitable(value) else value

        after_submission.__name__ = name
        after_submission.__qualname__ = f"{self._handle_type}.{name}"
        return after_submission

    def __reduce_ex__(self, protocol: object) -> str | tuple[object, ...]:
        if self.submitted:
            return _resolved_value, (self._submission.result(),)
        if not self._submission.done() or self._submission.cancelled():
            raise TypeError(f"{self._handle_type} was not submitted")
        failure = self._submission.exception()
        return _resolved_value, (failure,)

    def __repr__(self) -> str:
        if self.submitted:
            return repr(self._submission.result())
        if self.waits_for_approval:
            return f"<{self._handle_type} waits for an approval>"
        if self._submission.done():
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


def submit_call(
    call: Callable[[], Coroutine[object, object, object]], *, handle_type: str
) -> SubmittedHandle:
    """Schedule one submission in the running code's scope and return its Handle."""

    loop = asyncio.get_running_loop()
    context = copy_context()
    context.run(_SUBMITTING.set, True)
    submitted = SubmittedHandle(
        loop.create_task(
            call(), name=f"perdura-submission:{handle_type}", context=context
        ),
        handle_type=handle_type,
    )
    tracked = CURRENT_SUBMISSIONS.get()
    if tracked is not None:
        tracked.append(submitted)
    return submitted


def submitting_or_awaitable(
    call: Callable[[], Coroutine[object, object, object]],
    *,
    return_kind: str,
    handle_type: str,
) -> Awaitable[object] | SubmittedHandle:
    """A call's result: the submitted Handle for work with an end, else the coroutine.

    Without a running event loop nothing can be scheduled, so the call stays a
    coroutine for whichever loop later awaits it.
    """

    if submits_on_call(return_kind) and _loop_running():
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
    "SubmittedHandle",
    "bind_declared_handle_loader",
    "declared_handle_class",
    "resolve_submitted",
    "submit_call",
    "submits_in",
    "submits_on_call",
    "submitting_or_awaitable",
]
