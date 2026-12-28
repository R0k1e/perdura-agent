"""Stable Context references and exact invocation controls."""

from __future__ import annotations

import os
from typing import ClassVar

from perdura.abi.context import ContextAvailability, ContextLifecycle, ReferenceMode
from perdura.abi.context_observation import (
    ContextResultObservation,
    ContextSubscriptionObservation,
    ContextWorkObservation,
    UnreadableSubscription,
)
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.current_context import (
    get_sandbox_ctx,
)
from perdura.abi.json import JsonObject, project_boundary_path
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_transform import agent_visible_gist
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.tool.availability import (
    AVAILABLE,
    PERSONAL_ONLY,
    CallableAvailability,
)
from perdura.abi.tool.communication_message import (
    CommunicationMessageHandle,
    communication_message_handle,
)
from perdura.abi.tool.context_history import read_context_history
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.object_reference import read_current_fields
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.released_call import ReleasedCall
from perdura.abi.tool.search_plane import SearchPlane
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
    ExportId,
    MessageId,
    OperationId,
)
from pydantic import ConfigDict, Field, TypeAdapter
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


def _search_result_row(row: JsonObject) -> JsonObject:
    public = {
        key: value
        for key, value in row.items()
        if key not in {"context_id", "step_id", "mailbox", "observation"}
    }
    if "observation" in row:
        public["results"] = row["observation"]
    if "mailbox" in row:
        messages = _JSON_ROWS.validate_python(row["mailbox"])
        public["messages"] = [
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
class AgentHandle(BaseHandle):
    model_config = ConfigDict(arbitrary_types_allowed=True, validate_assignment=True)

    context_id: ContextId = Field(frozen=True)
    instructions: str | None = None
    parent_context_id: ContextId | None = Field(default=None, frozen=True)
    operation_id: OperationId | None = Field(default=None, frozen=True)
    lifecycle: ContextLifecycle = ContextLifecycle.OPEN
    revision: int = 0
    position: int = 0
    control_revision: int = 0
    paused: bool = False
    plan: tuple[ContextWorkObservation, ...] = ()
    active_subscriptions: tuple[ContextSubscriptionObservation, ...] = ()
    unreadable_subscriptions: tuple[UnreadableSubscription, ...] | None = None
    latest_result: ContextResultObservation | None = None
    # Whether its owner serves now. An unavailable Agent states the cause a
    # call through this Handle would be refused with.
    availability: ContextAvailability = ContextAvailability.AVAILABLE
    unavailable_cause: ContextUnavailableCause | None = None
    unavailable_failure: ContextOwnerFailure | None = None
    unavailable_reason: str | None = None

    def __repr__(self) -> str:
        return (
            f"<AgentHandle instructions={self.instructions!r} "
            f"lifecycle={self.lifecycle.value}>"
        )

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="AgentHandle",
        catalog_signed_methods=("delegate", "send"),
        released_as={
            "history": (
                ReleasedCall(name="agents.history", without={"step_seq": None}),
            ),
        },
        description="An Agent reference. state() reads instructions, lifecycle, paused, plan, active_subscriptions and latest_result when available, and availability with its cause and reason when the Agent cannot serve. Code reads the authorized Context snapshot.",
        resource_type="context",
        identity_fields=("context_id",),
        tier=HandleDisclosureTier.CHAIN,
        visible_prefix="agents",
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="instructions",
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
                        display_key="unreadable_subscriptions",
                        type_text="list[dict[str, str]]",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="latest_result",
                        type_text="ContextResultObservationDict | None",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="availability",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="unavailable_cause",
                        type_text="str | None",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="unavailable_failure",
                        type_text="str | None",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="unavailable_reason",
                        type_text="str | None",
                    ),
                )
            ),
            field_descriptions=(
                ("instructions", "Who this Agent is and what it is responsible for."),
                ("lifecycle", "Context lifecycle."),
                ("paused", "Whether input waits for resume."),
                ("plan", "Recorded Work progress."),
                ("active_subscriptions", "Active wake-ups and their next fire."),
                (
                    "unreadable_subscriptions",
                    "Subscriptions stored damaged, each {subscription_id, unreadable}: they fire nothing. Absent when there is none.",
                ),
                ("latest_result", "Latest recorded deliverable."),
                (
                    "availability",
                    "available, or unavailable when its owner cannot serve now.",
                ),
                (
                    "unavailable_cause",
                    "Why it is unavailable: definition_pin_unavailable, parent_unavailable or owner_failed; absent when Perdura cannot tell.",
                ),
                (
                    "unavailable_failure",
                    "What failed for owner_failed: records_invalid, store_failed, store_not_opened, open_files_exhausted, memory_exhausted, disk_full or other.",
                ),
                (
                    "unavailable_reason",
                    "The sentence a call through this Handle is refused with now.",
                ),
            ),
        ),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        custom_methods=(
            context_control_method_contract(
                "cancel",
                ContextHostOperation.CANCEL,
                "async def cancel() -> dict[str, object]",
                "Cancel this Agent's running inference and CodeRuns; its WorkItems stay open.",
            ),
            context_control_method_contract(
                "pause",
                ContextHostOperation.PAUSE,
                "async def pause() -> dict[str, object]",
                "Pause this Agent; its input waits until resume().",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "resume",
                ContextHostOperation.RESUME,
                "async def resume() -> dict[str, object]",
                "Resume this paused Agent.",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "attach_reference",
                ContextHostOperation.REFERENCE,
                "async def attach_reference(source: AgentHandle, *, resource: ExportId, mode: ReferenceMode, version: MessageId | None = None) -> dict[str, object]",
                "Attach an authorized export to this Agent. Use mode='pinned' with an exact version or mode='live' for the current publication. A reference grants no access.",
            ),
            context_control_method_contract(
                "history",
                ContextHostOperation.HISTORY,
                "async def history(*, limit: int = 20, before: str | None = None, work_item_id: str | None = None, refs: list[str] | None = None) -> dict[str, object]",
                "Read this Agent's records, newest first; pass next_before as before for older rows. work_item_id= filters to one WorkItem; refs= reads the records those ids name, as me.history(refs=...) does.",
            ),
            context_control_method_contract(
                "deliveries",
                ContextHostOperation.DELIVERIES,
                "async def deliveries() -> list[DeliveryDict]",
                "List the files this Agent's work delivered, newest first, whoever gave the work. Only the Agent that opened it lists them; copy one with fetch().",
            ),
            context_control_method_contract(
                "fetch",
                ContextHostOperation.FETCH,
                "async def fetch(delivery: str | dict[str, object], *, to: str | None = None) -> str",
                "Copy one delivered file, as it was delivered, into your own files and return its path. delivery is an item of deliveries() or its id. to is an absolute file path under me.workspace, me.userdir or me.agentdir, or a directory ending with '/'; by default me.agentdir/downloads. A taken name gets a numbered suffix. Read the path, or pass it on in files= of a send.",
            ),
            context_control_method_contract(
                "capabilities",
                ContextHostOperation.CAPABILITIES,
                "async def capabilities() -> dict[str, object]",
                "The Plugins and applications this Agent can use now, as me.capabilities() gives your own. Only the Agent that opened it reads them.",
            ),
            context_control_method_contract(
                "search",
                ContextHostOperation.SEARCH,
                "async def search(query: str, plane: Literal['messages', 'code', 'results'] = 'messages', limit: int | None = None) -> list[dict[str, object]]",
                "Search this Agent's messages, code or call results; Agents below it are not searched.",
            ),
            handle_method_contract(
                "send",
                description="Send text and files to this Agent; await the returned Message Handle's response() for its answer.",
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
                    "Delegate a task to this Agent as a WorkItem it owns. Await the returned WorkItemHandle for its "
                    "result; a failed or abandoned item raises with the owner's note. "
                    "returns= is a type or JSON Schema the result must match; inputs= "
                    "is a JSON object sent with the task; parent= is your WorkItem "
                    "this serves, and cancelling it asks this Agent to stop. "
                    "Then its result['files'] names the delivered files and "
                    "result['attachments'] gives the path of your copy of each."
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
                "Close this Agent and every Agent below it once their running work settles. Returns at once; state()['lifecycle'] reads closed when done.",
            ),
            context_control_method_contract(
                "reopen",
                ContextHostOperation.REOPEN,
                'async def reopen() -> {"context_id": str, "lifecycle": str, "revision": int}',
                "Reopen this closed Agent with the Agents its close stopped. An open one reads unchanged.",
            ),
            context_control_method_contract(
                "rename",
                ContextHostOperation.RENAME,
                'async def rename(title: str) -> {"context_id": str, "title": str, "instructions": str, "lifecycle": str, "revision": int}',
                "Give this workspace the title the person asked for, as their rename does.",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "revise",
                ContextHostOperation.REVISE,
                'async def revise(instructions: str) -> {"context_id": str, "title": str, "instructions": str, "lifecycle": str, "revision": int}',
                "Replace this workspace's instructions with the revised ones; the workspace is told of the change.",
                availability=PERSONAL_ONLY,
            ),
            context_control_method_contract(
                "cancel_subscription",
                ContextHostOperation.CANCEL_SUBSCRIPTION,
                'async def cancel_subscription(subscription: str | dict[str, object]) -> {"subscription_id": str, "status": str}',
                "Cancel one of this workspace's subscriptions: an item of state()['active_subscriptions'] or its subscription_id. status is cancelled, or already_ended.",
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

    async def read_current(self) -> bool | None:
        return await read_current_fields(self, str(self.context_id))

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

    class attach_reference(HandleTool):
        async def __call__(
            self,
            source: AgentHandle,
            *,
            resource: ExportId,
            mode: ReferenceMode,
            version: MessageId | None = None,
        ) -> JsonObject:
            if (mode == ReferenceMode.PINNED) != (version is not None):
                raise ValueError("Only a pinned reference requires an exact version")
            return _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle,
                    ContextHostOperation.REFERENCE,
                    {
                        "source_context_id": source.context_id,
                        "export_id": resource,
                        "mode": mode,
                        "version": version,
                    },
                )
            )

    class history(HandleTool):
        async def __call__(
            self,
            *,
            limit: int = 20,
            before: str | None = None,
            work_item_id: str | None = None,
            refs: list[str] | tuple[str, ...] | None = None,
        ) -> JsonObject:
            handle = self._handle
            if not isinstance(handle, AgentHandle):
                raise TypeError("history requires an AgentHandle receiver")
            return await read_context_history(
                handle.context_id,
                limit=limit,
                before=before,
                work_item_id=work_item_id,
                refs=refs,
            )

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

    class capabilities(HandleTool):
        async def __call__(self) -> JsonObject:
            return _JSON_OBJECT.validate_python(
                await _context_call(self._handle, ContextHostOperation.CAPABILITIES)
            )

    class search(HandleTool):
        async def __call__(
            self,
            query: str,
            plane: SearchPlane = SearchPlane.MESSAGES,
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
        async def __call__(self, instructions: str) -> JsonObject:
            if not isinstance(instructions, str) or not instructions.strip():
                raise ValueError("revise: instructions must be non-empty text")
            return _JSON_OBJECT.validate_python(
                await _context_call(
                    self._handle,
                    ContextHostOperation.REVISE,
                    {"instructions": instructions},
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
                    "cancel_subscription takes an item of "
                    "state()['active_subscriptions'] or its subscription_id"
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


__all__ = [
    "AgentHandle",
    "context_control_method_contract",
]
