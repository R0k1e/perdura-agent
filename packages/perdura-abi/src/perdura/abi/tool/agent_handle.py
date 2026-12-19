"""Stable Context references and exact invocation controls."""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.context import (
    ContextGoalStatus,
    ContextLifecycle,
)
from perdura.abi.context_observation import (
    ContextResultObservation,
    ContextSubscriptionObservation,
    ContextWorkObservation,
)
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.python_value import PythonReturnContract
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.availability import (
    AVAILABLE,
    PERSONAL_ONLY,
    CallableAvailability,
)
from perdura.abi.tool.communication_message import (
    CommunicationMessageHandle,
    communication_message_handle,
)
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleProjectionSelect,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    ToolGist,
    ToolReturnKind,
    handle_method_contract,
)
from perdura.abi.tool.submitted_handle import declared_handle_class
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
)
from pydantic import ConfigDict, Field, PrivateAttr, TypeAdapter
from pydantic_core import to_jsonable_python

_JSON_OBJECT = TypeAdapter(JsonObject)
_JSON_ROWS = TypeAdapter(list[JsonObject])


CONTEXT_SEARCH_TOOL_MODULE = "agents.search"
"""The withdrawable name of the Context history search.

Not a registered tool module. A run whose model sees a raw transcript lists it
among its withdrawn modules, so ``AgentHandle.search`` leaves the catalog and
the live Handle type, and every passage that teaches it is dropped.
"""

AGENT_CREATE_SURFACE = "agents.create"
"""The withdrawable name of the worker creation entrance.

Not a registered tool module, and not a reason to drop ``AgentHandle``. When
the admitted ``subagents_enabled`` preference is false, the documentation
snapshot omits the ``agents.create`` tool and lists this name among its
withdrawn modules, so the creation teaching leaves the manuals. The snapshot
does not unregister the call.
"""

CONTEXT_SEARCH_HANDLE_TYPE = "AgentHandle"
CONTEXT_SEARCH_METHOD = "search"


def context_control_method_contract(
    name: str,
    operation: ContextHostOperation,
    signature: str,
    description: str,
    *,
    gist: ToolGist = ToolGist.VALUE,
    availability: CallableAvailability = AVAILABLE,
) -> HandleMethodSpec:
    return handle_method_contract(
        name,
        availability=availability,
        description=description,
        signature=signature,
        executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
        return_kind=ToolReturnKind.VALUE,
        gist=gist,
        kernel_ops=frozenset({operation.value}),
        result_authority=MessageAuthority.RUNTIME,
    )


async def _context_call(
    handle: BaseHandle,
    operation: ContextHostOperation,
    payload: JsonObject | None = None,
) -> object:
    return await get_sandbox_ctx().sys_call(
        operation.value, {**(payload or {}), **handle.identity_data()}
    )


def _return_schema(returns: object | None) -> tuple[JsonObject | None, object | None]:
    """A ``returns`` declaration as a JSON Schema, and the Python type it came from."""

    if returns is None:
        return None, None
    if isinstance(returns, dict):
        return _JSON_OBJECT.validate_python(returns), None
    return _JSON_OBJECT.validate_python(TypeAdapter(returns).json_schema()), returns


def _parent_reference(parent: object) -> JsonObject:
    if isinstance(parent, BaseHandle):
        identity = parent.identity_data()
        context_id = identity.get("context_id")
        work_item_id = identity.get("work_item_id")
    else:
        context_id = get_sandbox_ctx().context_id
        work_item_id = parent
    if not isinstance(work_item_id, str) or not isinstance(context_id, str):
        raise TypeError("parent= takes one of your WorkItemHandles or its id")
    return {"context_id": context_id, "work_item_id": work_item_id}


@builtin_handle
class AgentHandle(BaseHandle):
    model_config = ConfigDict(arbitrary_types_allowed=True, validate_assignment=True)

    context_id: ContextId = Field(frozen=True)
    goal: str | None = None
    parent_context_id: ContextId | None = Field(default=None, frozen=True)
    operation_id: OperationId | None = Field(default=None, frozen=True)
    lifecycle: ContextLifecycle = ContextLifecycle.OPEN
    goal_status: ContextGoalStatus = ContextGoalStatus.PENDING
    revision: int = 0
    position: int = 0
    control_revision: int = 0
    paused: bool = False
    plan: tuple[ContextWorkObservation, ...] = ()
    active_subscriptions: tuple[ContextSubscriptionObservation, ...] = ()
    latest_result: ContextResultObservation | None = None
    _arguments: dict[str, object] = PrivateAttr(default_factory=dict)
    _returns: PythonReturnContract | None = PrivateAttr(default=None)
    _opened_message_id: MessageId | None = PrivateAttr(default=None)

    def __repr__(self) -> str:
        return (
            f"<AgentHandle goal={self.goal!r} status={self.goal_status.value} "
            f"lifecycle={self.lifecycle.value}>"
        )

    def _bind_goal(
        self,
        arguments: dict[str, object],
        returns: PythonReturnContract | None,
        opened_message_id: MessageId | None,
    ) -> None:
        self._arguments = arguments
        self._returns = returns
        self._opened_message_id = opened_message_id

    @property
    def opened_message_id(self) -> MessageId:
        if self._opened_message_id is None:
            raise ValueError("Only the bound current Context carries its goal Message")
        return self._opened_message_id

    @property
    def args(self) -> dict[str, object]:
        return self._arguments

    @property
    def returns(self) -> PythonReturnContract | None:
        return self._returns

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="AgentHandle",
        catalog_signed_methods=("delegate", "send"),
        description="An Agent reference. state() reads a flat, Step-frozen dict: goal, status, lifecycle, paused, plan, active_subscriptions and latest_result when available. Each Step refreshes held Handles.",
        resource_type="context",
        identity_fields=("context_id",),
        tier=HandleDisclosureTier.CHAIN,
        visible_prefix="agents",
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT, display_key="goal"
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="status",
                        source_key="goal_status",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT, display_key="lifecycle"
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="paused",
                        type_text="bool",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="plan",
                        type_text="list[ContextWorkObservationDict]",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="active_subscriptions",
                        type_text="list[ContextSubscriptionObservationDict]",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="latest_result",
                        type_text="ContextResultObservationDict | None",
                    ),
                )
            ),
            field_descriptions=(
                ("goal", "Current goal."),
                ("status", "Pending, returned, failed or closed."),
                ("lifecycle", "Context lifecycle."),
                ("paused", "Whether input waits for resume."),
                ("plan", "Recorded Work progress."),
                ("active_subscriptions", "Active wake-ups and their next fire."),
                ("latest_result", "Latest recorded deliverable."),
            ),
        ),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        custom_methods=(
            context_control_method_contract(
                "cancel",
                ContextHostOperation.CANCEL,
                "async def cancel() -> dict[str, object]",
                "Cancel this Agent's current execution when its Context processes the command; its goal stays pending. To end the Agent, use close().",
            ),
            context_control_method_contract(
                "pause",
                ContextHostOperation.PAUSE,
                "async def pause() -> dict[str, object]",
                "Pause this Agent when its Context processes the command. Incoming messages wait until resume().",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "resume",
                ContextHostOperation.RESUME,
                "async def resume() -> dict[str, object]",
                "Resume this paused Agent when its Context processes the command.",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "history",
                ContextHostOperation.HISTORY,
                "async def history(*, limit: int = 20, before: str | None = None, work_item_id: str | None = None) -> dict[str, object]",
                "Read this Agent's recorded execution. Pass next_before as before for older rows. Filter by work_item_id for execution recorded against one WorkItem.",
            ),
            handle_method_contract(
                "send",
                description="Send text/files to this Agent; keep its Message Handle to wait for a reply.",
                signature="async def send(text: str, *, files: list[str] | None = None) -> CommunicationMessageHandle",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.HANDLE,
                return_handle_type="CommunicationMessageHandle",
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({ContextHostOperation.SEND.value}),
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "delegate",
                description=(
                    "Delegate a task to this Agent: one message plus the WorkItem it owns, "
                    "created when it receives the task. Await the returned WorkItemHandle "
                    "for its result; a failed or abandoned item raises with the owner's note. "
                    "done_when states when it is done. returns= is a type or a JSON Schema the "
                    "result must match. inputs= is a JSON object handed over with the task. "
                    "parent= is your own WorkItem this delegation is for; cancelling it asks "
                    "this Agent to stop. files= are paths sent with the task."
                ),
                signature=(
                    "async def delegate(task: str, *, done_when: str | list[str] | None = None, "
                    "returns: type | dict | None = None, inputs: dict | None = None, "
                    "parent: WorkItemHandle | str | None = None, files: list[str] | None = None) "
                    "-> WorkItemHandle"
                ),
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                # WorkItemHandle belongs to the work Plugin, which this
                # declaration cannot reference; the call builds it in process.
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({ContextHostOperation.DELEGATE.value}),
                result_authority=MessageAuthority.RUNTIME,
            ),
            context_control_method_contract(
                "close",
                ContextHostOperation.CLOSE,
                'async def close() -> {"context_id": str, "lifecycle": str, "revision": int}',
                "Request close of a Context below your own; it and every open Context below it close once their Runs settle. Returns the accepted lifecycle without waiting; closing is pending and closed confirms final closure.",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "reopen",
                ContextHostOperation.REOPEN,
                'async def reopen() -> {"context_id": str, "lifecycle": str, "revision": int}',
                "Reopen this closed Agent below your own with the agents its close stopped; Personal also reopens any of its workspaces, whoever opened it. An open one reads unchanged.",
            ),
            context_control_method_contract(
                "rename",
                ContextHostOperation.RENAME,
                'async def rename(title: str) -> {"context_id": str, "title": str, "goal": str, "lifecycle": str, "revision": int}',
                "Give this workspace the title the person asked for, as their rename does.",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "revise",
                ContextHostOperation.REVISE,
                'async def revise(goal: str) -> {"context_id": str, "title": str, "goal": str, "lifecycle": str, "revision": int}',
                "Replace this workspace's goal with the revised one; a returned goal becomes pending again.",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "delete",
                ContextHostOperation.DELETE,
                'async def delete() -> {"context_id": str, "title": str, "deleted_context_ids": list[str]}',
                "Delete this closed workspace with its files, records and agents. The person approves it on a card naming the workspace; a denied card leaves it intact. close() it first.",
                availability=PERSONAL_ONLY,
            ),
        ),
    )

    class cancel(HandleTool):
        async def __call__(self) -> JsonObject:
            return _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle,
                    ContextHostOperation.CANCEL,
                )
            )

    class pause(HandleTool):
        async def __call__(self) -> JsonObject:
            return _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle,
                    ContextHostOperation.PAUSE,
                )
            )

    class resume(HandleTool):
        async def __call__(self) -> JsonObject:
            return _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle,
                    ContextHostOperation.RESUME,
                )
            )

    class history(HandleTool):
        async def __call__(
            self,
            *,
            limit: int = 20,
            before: str | None = None,
            work_item_id: str | None = None,
        ) -> JsonObject:
            arguments: JsonObject = {"limit": limit}
            if before is not None:
                arguments["before"] = before
            if work_item_id is not None:
                arguments["work_item_id"] = work_item_id
            result = _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle,
                    ContextHostOperation.HISTORY,
                    arguments,
                )
            )
            page: JsonObject = {
                "n": result["n"],
                "items": [
                    {key: value for key, value in row.items() if key != "step_id"}
                    for row in _JSON_ROWS.validate_python(result["items"])
                ],
            }
            if "next_before" in result:
                page["next_before"] = result["next_before"]
            return page

    class send(HandleTool):
        async def __call__(
            self, text: str, *, files: list[str] | None = None
        ) -> CommunicationMessageHandle:
            handle = self._handle
            if not isinstance(handle, AgentHandle):
                raise TypeError("Send requires a AgentHandle receiver")
            return communication_message_handle(
                await _context_call(
                    handle,
                    ContextHostOperation.SEND,
                    {"message": text, "files": list(files or ())},
                )
            )

    class delegate(HandleTool):
        async def __call__(
            self,
            task: str,
            *,
            done_when: str | list[str] | None = None,
            returns: object | None = None,
            inputs: dict[str, object] | None = None,
            parent: object | None = None,
            files: list[str] | None = None,
        ) -> BaseHandle:
            handle = self._handle
            if not isinstance(handle, AgentHandle):
                raise TypeError("delegate requires an AgentHandle receiver")
            if not isinstance(task, str) or not task.strip():
                raise ValueError("delegate: task must be non-empty text")
            schema, python_type = _return_schema(returns)
            payload: JsonObject = {"task": task, "files": list(files or ())}
            if done_when is not None:
                payload["done_when"] = (
                    [done_when] if isinstance(done_when, str) else list(done_when)
                )
            if schema is not None:
                payload["returns"] = schema
            if inputs is not None:
                payload["inputs"] = _JSON_OBJECT.validate_python(
                    to_jsonable_python(inputs)
                )
            if parent is not None:
                payload["parent"] = _parent_reference(parent)
            value = _JSON_OBJECT.validate_python(
                await _context_call(handle, ContextHostOperation.DELEGATE, payload)
            )
            item_class = declared_handle_class("WorkItemHandle")
            if item_class is None:
                raise RuntimeError("WorkItemHandle is not declared in this process")
            item = item_class.model_validate(
                {
                    "context_id": value["context_id"],
                    "work_item_id": value["work_item_id"],
                    "goal": value.get("goal", task),
                    "phase": value.get("phase", "active"),
                }
            )
            bind = getattr(item, "bind_returns", None)
            if python_type is not None and callable(bind):
                bind(python_type)
            if not isinstance(item, BaseHandle):
                raise TypeError("WorkItemHandle is not a Handle")
            return item

    class close(HandleTool):
        async def __call__(self) -> JsonObject:
            return _JSON_OBJECT.validate_python(
                await _context_call(self._handle, ContextHostOperation.CLOSE)
            )

    class reopen(HandleTool):
        async def __call__(self) -> JsonObject:
            return _JSON_OBJECT.validate_python(
                await _context_call(self._handle, ContextHostOperation.REOPEN)
            )

    class rename(HandleTool):
        async def __call__(self, title: str) -> JsonObject:
            if not isinstance(title, str) or not title.strip():
                raise ValueError("rename: title must be non-empty text")
            return _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle, ContextHostOperation.RENAME, {"title": title}
                )
            )

    class revise(HandleTool):
        async def __call__(self, goal: str) -> JsonObject:
            if not isinstance(goal, str) or not goal.strip():
                raise ValueError("revise: goal must be non-empty text")
            return _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle, ContextHostOperation.REVISE, {"goal": goal}
                )
            )

    class delete(HandleTool):
        async def __call__(self) -> JsonObject:
            return _JSON_OBJECT.validate_python(
                await _context_call(self._handle, ContextHostOperation.DELETE)
            )


__all__ = [
    "AgentHandle",
    "context_control_method_contract",
]
