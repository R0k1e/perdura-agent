"""Stable Context references and exact invocation controls."""

from __future__ import annotations

import os
from typing import ClassVar

from perdura.abi.context import (
    ContextGoalStatus,
    ContextLifecycle,
    ReferenceMode,
)
from perdura.abi.context_observation import (
    ContextResultObservation,
    ContextSubscriptionObservation,
    ContextWorkObservation,
)
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.python_value import PythonReturnContract
from perdura.abi.json import JsonObject, project_boundary_path
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_transform import agent_visible_gist
from perdura.abi.tool.async_result import HandleResultUnavailable, read_async_result
from perdura.abi.tool.availability import (
    AVAILABLE,
    PERSONAL_ONLY,
    CallableAvailability,
)
from perdura.abi.tool.communication_message import (
    CommunicationMessageHandle,
    communication_message_handle,
)
from perdura.abi.tool.gist import shape_digest
from perdura.abi.tool.handle import BaseHandle, HandleTool, ResultCapability
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.search_plane import SearchPlane
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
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
from perdura.primitive.identities import (
    ContextId,
    ExportId,
    MessageId,
    OperationId,
)
from pydantic import ConfigDict, Field, PrivateAttr, TypeAdapter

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


def _search_result_row(row: JsonObject) -> JsonObject:
    public = {
        key: value
        for key, value in row.items()
        if key not in {"context_id", "step_id", "mailbox"}
    }
    if "mailbox" in row:
        messages = _JSON_ROWS.validate_python(row["mailbox"])
        public["mailbox"] = [
            {
                "name": _JSON_OBJECT.validate_python(message["meta"])["name"],
                "at": _JSON_OBJECT.validate_python(message["meta"])["at"],
                "gist": agent_visible_gist(
                    _JSON_OBJECT.validate_python(message["data"])
                ),
            }
            for message in messages
        ]
    return public


@builtin_handle
class AgentHandle(ResultCapability, BaseHandle):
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

    @classmethod
    def result_digest(cls, value: object) -> object:
        return {key: item for key, item in shape_digest(value).items() if key != "head"}

    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.CONTEXT_GOAL,
        handle_type="AgentHandle",
        catalog_signed_methods=("result", "send"),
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
        protocols=(
            AsyncResultProtocol(
                required_identity_fields=("context_id",),
                method=handle_method_contract(
                    "result",
                    description="Read this Agent's goal outcome: its typed value, or None after a return without a return shape. Suspension, pause and cancellation leave a pending goal pending; goal failure, or close before any outcome, raises.",
                    signature="async def result() -> object",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.DIGEST,
                    kernel_ops=frozenset({"operation.result.read"}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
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
            ),
            context_control_method_contract(
                "resume",
                ContextHostOperation.RESUME,
                "async def resume() -> dict[str, object]",
                "Resume this paused Agent when its Context processes the command.",
            ),
            context_control_method_contract(
                "history",
                ContextHostOperation.HISTORY,
                "async def history(*, limit: int = 20, step_seq: int | None = None, before: str | None = None, work_item_id: str | None = None) -> dict[str, object]",
                "Read this Agent's recorded execution. Pass next_before as before for older rows, or select an exact Step by number. Filter by work_item_id for execution recorded against one WorkItem.",
            ),
            context_control_method_contract(
                "deliveries",
                ContextHostOperation.DELIVERIES,
                "async def deliveries() -> list[DeliveryDict]",
                "List what this Agent delivered, newest first: its current file results. Each item has id, kind ('result'), name, media_type, size and delivered_at. Only the Agent that opened this Agent lists them; a delivered file is copied with fetch().",
            ),
            context_control_method_contract(
                "fetch",
                ContextHostOperation.FETCH,
                "async def fetch(delivery: str | dict[str, object], *, to: str | None = None) -> str",
                "Copy one delivered file, exactly as it was delivered, into your own files and return its path; later changes to the Agent's own file do not show. delivery is an item of deliveries() or its id. to is an absolute file path under me.workspace, me.userdir or me.agentdir, or a directory ending with '/'; by default the file is saved under me.agentdir/downloads. A taken name gets a numbered suffix, nothing is overwritten. Read the path, or pass it to send(files=[path]) to forward it.",
            ),
            context_control_method_contract(
                "search",
                ContextHostOperation.SEARCH,
                "async def search(query: str, plane: SearchPlane = 'mailbox', limit: int | None = None) -> list[dict[str, object]]",
                "Search this Agent's code, Mailbox or observations. plane is 'mailbox' (default), 'code' or 'observation'; descendants are not searched implicitly.",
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
            context_control_method_contract(
                "capabilities",
                ContextHostOperation.CAPABILITIES,
                "async def capabilities() -> ContextCapabilitiesDict",
                "Read the Plugins, configuration and tool documentation in effect for this Agent.",
            ),
            context_control_method_contract(
                "close",
                ContextHostOperation.CLOSE,
                'async def close() -> {"context_id": str, "lifecycle": str, "revision": int}',
                "Request close of a Context below your own; it and every open Context below it close once their Runs settle. Returns the accepted lifecycle without waiting; closing is pending and closed confirms final closure. result() and wait(child) observe the goal outcome, not final closure.",
            ),
            context_control_method_contract(
                "reopen",
                ContextHostOperation.REOPEN,
                'async def reopen() -> {"context_id": str, "lifecycle": str, "revision": int}',
                "Reopen a closed workspace, whoever opened it, with the agents its close stopped; an open one reads unchanged.",
                availability=PERSONAL_ONLY,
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
                "cancel_subscription",
                ContextHostOperation.CANCEL_SUBSCRIPTION,
                'async def cancel_subscription(subscription: str | dict[str, object]) -> {"subscription_id": str, "status": str}',
                "Cancel one of this workspace's subscriptions: an item of state()['active_subscriptions'] or its subscription_id.",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "delete",
                ContextHostOperation.DELETE,
                'async def delete() -> {"context_id": str, "title": str, "deleted_context_ids": list[str]}',
                "Delete this closed workspace with its files, records and agents. The person approves it on a card naming the workspace; a denied card leaves it intact. close() it first.",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "attach_reference",
                ContextHostOperation.REFERENCE,
                "async def attach_reference(source: AgentHandle, *, resource: ExportId, mode: ReferenceMode, version: MessageId | None = None) -> ContextReferenceDict",
                "Attach an authorized source export. A link never grants source access or imports its policies.",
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
            step_seq: int | None = None,
            before: str | None = None,
            work_item_id: str | None = None,
        ) -> JsonObject:
            arguments: JsonObject = {"limit": limit, "step_seq": step_seq}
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

    class deliveries(HandleTool):
        async def __call__(self) -> list[JsonObject]:
            result = _JSON_OBJECT.validate_python(
                await _context_call(self._handle, ContextHostOperation.DELIVERIES)
            )
            return _JSON_ROWS.validate_python(result["items"])

    class fetch(HandleTool):
        async def __call__(
            self,
            delivery: str | JsonObject,
            *,
            to: str | os.PathLike[str] | None = None,
        ) -> str:
            delivery_id = delivery if isinstance(delivery, str) else delivery.get("id")
            if not isinstance(delivery_id, str) or not delivery_id:
                raise ValueError("fetch takes an item of deliveries() or the id of one")
            result = await _context_call(
                self._handle,
                ContextHostOperation.FETCH,
                {
                    "delivery": delivery_id,
                    "to": to
                    if to is None or isinstance(to, str)
                    else project_boundary_path(to),
                },
            )
            if not isinstance(result, str):
                raise TypeError("A fetch returns the written path")
            return result

    class search(HandleTool):
        async def __call__(
            self,
            query: str,
            plane: SearchPlane = SearchPlane.MAILBOX,
            limit: int | None = None,
        ) -> list[JsonObject]:
            if not query.strip() or (limit is not None and limit < 1):
                raise ValueError(
                    "Search requires a query and a positive optional limit"
                )
            result = _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle,
                    ContextHostOperation.SEARCH,
                    {"query": query, "plane": SearchPlane(plane).value, "limit": limit},
                )
            )
            rows = _JSON_ROWS.validate_python(result["items"])
            return [_search_result_row(row) for row in rows]

    class result(HandleTool):
        async def __call__(self) -> object:
            handle = self._handle
            if not isinstance(handle, AgentHandle) or handle.operation_id is None:
                raise HandleResultUnavailable(
                    "This Context reference has no creator result operation"
                )
            value = await read_async_result(handle, operation_id=handle.operation_id)
            return type(handle).result_outcome(value)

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

    class capabilities(HandleTool):
        async def __call__(self) -> JsonObject:
            return _JSON_OBJECT.validate_python(
                await _context_call(self._handle, ContextHostOperation.CAPABILITIES)
            )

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

    class cancel_subscription(HandleTool):
        async def __call__(self, subscription: str | JsonObject) -> JsonObject:
            identity = (
                subscription
                if isinstance(subscription, str)
                else subscription.get("subscription_id")
            )
            if not isinstance(identity, str) or not identity:
                raise ValueError(
                    "cancel_subscription takes an item of state()['active_subscriptions'] "
                    "or its subscription_id"
                )
            return _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle,
                    ContextHostOperation.CANCEL_SUBSCRIPTION,
                    {"subscription_id": identity},
                )
            )

    class delete(HandleTool):
        async def __call__(self) -> JsonObject:
            return _JSON_OBJECT.validate_python(
                await _context_call(self._handle, ContextHostOperation.DELETE)
            )

    class attach_reference(HandleTool):
        async def __call__(
            self,
            source: AgentHandle,
            *,
            resource: ExportId,
            mode: ReferenceMode,
            version: MessageId | None = None,
        ) -> JsonObject:
            handle = self._handle
            if not isinstance(handle, AgentHandle):
                raise TypeError("Reference requires a AgentHandle receiver")
            if (mode is ReferenceMode.PINNED) != (version is not None):
                raise ValueError("Only a pinned reference requires an exact version")
            return _JSON_OBJECT.validate_python(
                await get_sandbox_ctx().sys_call(
                    ContextHostOperation.REFERENCE.value,
                    {
                        "context_id": handle.context_id,
                        "source_context_id": source.context_id,
                        "export_id": resource,
                        "mode": mode.value,
                        "version": version,
                    },
                )
            )


__all__ = [
    "AgentHandle",
    "context_control_method_contract",
]
