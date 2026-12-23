"""Agent capability for one canonical WorkItem in Context-owned WorkState."""

from collections.abc import Generator
from dataclasses import dataclass
from typing import ClassVar

from perdura.abi.execution.current_context import (
    get_sandbox_ctx,
    get_sandbox_ctx_optional,
)
from perdura.abi.execution.work_claim import claim_clauses
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.availability import AVAILABLE, CallableAvailability
from perdura.abi.tool.definition import ToolReturnKind
from perdura.abi.tool.handle import BaseHandle, HandleTool, handle_states
from perdura.abi.tool.object_reference import read_current_fields
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleProjectionSource,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    HandleVectorSummaryProjection,
    ToolEffect,
    ToolGist,
    handle_method_contract,
)
from perdura.plugins.builtin.work.tools import work_handle_tools as _work_tools
from perdura.plugins.builtin.work.tools.work_item_state import (
    WORK_ITEM_ALWAYS_PRESENT,
    WORK_ITEM_STATE_FIELD_DESCRIPTIONS,
)
from pydantic import ConfigDict, Field, PrivateAttr, TypeAdapter, field_validator


@dataclass(frozen=True, slots=True)
class UnlocatedWorkRef:
    """A cited Message no view bound to this code holds.

    It keeps the ref's place in ``refs`` and states its id, so a ref
    is never dropped silently.
    """

    message_id: str

    def __repr__(self) -> str:
        return f"<ref message_id={self.message_id!r}: read it with me.get(message_id)>"


def _method(
    name: str,
    *,
    description: str,
    signature: str,
    kernel_operation: str,
    effect: ToolEffect = ToolEffect.MUTATE,
    availability: CallableAvailability = AVAILABLE,
) -> HandleMethodSpec:
    return handle_method_contract(
        name,
        description=description,
        signature=signature,
        availability=availability,
        executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        kernel_ops=frozenset({kernel_operation}),
        effect=effect,
        result_authority=MessageAuthority.RUNTIME,
    )


class WorkItemNotCompleted(RuntimeError):
    """An awaited WorkItem ended failed or abandoned instead of completed."""

    def __init__(self, *, work_item_id: str, outcome: str, note: object) -> None:
        self.work_item_id = work_item_id
        self.outcome = outcome
        self.note = note if isinstance(note, str) else None
        super().__init__(
            f"WorkItem {work_item_id} ended {outcome}"
            + (f": {self.note}" if self.note else "")
        )


@builtin_handle
class WorkItemHandle(BaseHandle):
    """Non-authoritative capability over one WorkItemRecord."""

    model_config = ConfigDict(arbitrary_types_allowed=True, validate_assignment=True)

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="WorkItemHandle",
        tier=HandleDisclosureTier.RESIDENT,
        description=(
            "Durable control surface for one WorkItem. Phase ready means created "
            "and not yet started."
        ),
        visible_prefix="work.item",
        resource_type="work_item",
        identity_fields=("context_id", "work_item_id"),
        custom_methods=(
            _method(
                "start",
                description=(
                    "Start this ready WorkItem, or reopen a completed one for more work. A cancelled WorkItem cannot be started. "
                    "To revise a deliverable you already completed, start this item again and complete with the revised file at the same path."
                ),
                signature="async def start() -> WorkItemHandleStateDict",
                kernel_operation="work.start",
            ),
            _method(
                "complete",
                description=(
                    "Complete this active WorkItem; the returned phase confirms it. "
                    "result= is the value whoever delegated the item receives: a JSON value, a pydantic "
                    "model or a dataclass, checked against the returns= the delegator declared; a "
                    "placeholder or a mismatch raises and the item stays active. "
                    "files= delivers Work results, one history per path. Changed bytes make the next version. "
                    "To announce the delivery, pass the returned result['attachments'] to files= on the outgoing message. "
                    "title= names what the result is and defaults to the goal; Perdura numbers its versions, "
                    "so the title carries no version number; with no files there is no result. "
                    "Completing states that done_when is now true and runs no check, so call it in the "
                    "block that did the work. If done_when cannot be met, cancel instead of producing "
                    "something only so completion can fire."
                ),
                signature="async def complete(*, result: object = <none>, files: list[str] = [], title: str | None = None) -> WorkItemTerminalResultDict",
                kernel_operation="work.complete",
            ),
            _method(
                "update",
                description=(
                    "Change the goal or the done_when sentence of this ready or active WorkItem "
                    "when an observation shows it was wrong; done_when "
                    "follows work.create's rule. waiting_for= declares what the item now waits "
                    "for: a card, a sent message, an Operation's Handle, another WorkItem or "
                    "its id; the wait shows on the item and clears when that thing ends. "
                    "progress= is one line the delegator and the Dashboard show. "
                    "A change that drops a path or file-name token (such as ~/x, ./x, /x or name.ext) from the prior done_when while that token is still in the goal is refused. Start a completed item before updating it."
                ),
                signature="async def update(*, goal: str | None = None, done_when: str | list[str] | None = None, waiting_for: object | None = None, progress: str | None = None) -> WorkItemHandleStateDict",
                kernel_operation="work.update",
            ),
            _method(
                "cancel",
                description=(
                    "On a WorkItem you delegated, cancel asks its owner to stop; the owner settles it. "
                    "On your own ready or active WorkItem: result='abandoned' means it is no longer wanted; result='failed' means every available route was tried without meeting the goal and requires note= describing what you tried and where you got stuck. A completed or cancelled item is returned unchanged. The returned phase confirms this item is terminal; Cancellation reports nothing to the person; send them a message when needed."
                ),
                signature=(
                    "async def cancel(result: Literal['abandoned', 'failed'] = 'abandoned', "
                    "note: str | None = None) -> WorkItemTerminalResultDict"
                ),
                kernel_operation="work.cancel",
            ),
        ),
        catalog_signed_methods=(
            "start",
            "complete",
            "update",
            "cancel",
        ),
        state=HandleStateSpec(
            field_descriptions=WORK_ITEM_STATE_FIELD_DESCRIPTIONS,
            always_present=WORK_ITEM_ALWAYS_PRESENT,
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(display_key="phase"),
                    HandleScalarProjection(display_key="goal", clip=80),
                    HandleScalarProjection(
                        display_key="done_when", clip=80, type_text="list[str]"
                    ),
                    HandleVectorSummaryProjection(
                        source_key="ref_displays",
                        display_key="refs",
                        count_key="ref_count",
                        head=3,
                        sep="; ",
                    ),
                    HandleScalarProjection(
                        display_key="waiting_for",
                        source=HandleProjectionSource.DETAILS_ONLY,
                        type_text="dict[str, str] | None",
                    ),
                    HandleScalarProjection(
                        display_key="result",
                        source=HandleProjectionSource.DETAILS_ONLY,
                        type_text="dict[str, object] | None",
                    ),
                )
            ),
        ),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
    )

    work_item_id: str = Field(frozen=True)
    context_id: str = Field(frozen=True)
    goal: str = ""
    done_when: tuple[str, ...] = ()
    phase: str = "ready"

    @field_validator("done_when", mode="before")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...]:
        return claim_clauses(value)

    # The kernel's ref records; `refs` resolves each to what it cites.
    ref_records: tuple[JsonObject, ...] = ()
    ref_displays: tuple[str, ...] = ()
    result: JsonObject | None = None
    waiting_for: JsonObject | None = None
    progress: str | None = None
    _returns_type: object | None = PrivateAttr(default=None)

    def bind_returns(self, returns: object) -> None:
        """Keep the Python type the delegator declared, to rebuild the result."""

        self._returns_type = returns

    def __await__(self) -> Generator[object, None, object]:
        return self._await_completion().__await__()

    async def _await_completion(self) -> object:
        """Wait for this WorkItem to end and return its result.

        A failed or abandoned item raises ``WorkItemNotCompleted`` with the
        owner's note. A result declared with a Python type comes back as it.
        """

        value = await get_sandbox_ctx().sys_call(
            "work.await_completion", self._command_payload()
        )
        self._apply_work_item(value, operation="work.await_completion")
        outcome = value.get("outcome") if isinstance(value, dict) else None
        if outcome != "completed":
            raise WorkItemNotCompleted(
                work_item_id=self.work_item_id,
                outcome=str(outcome),
                note=value.get("note") if isinstance(value, dict) else None,
            )
        returned = value.get("returned") if isinstance(value, dict) else None
        if not isinstance(returned, dict):
            return None
        result = returned.get("value")
        if self._returns_type is not None:
            return TypeAdapter(self._returns_type).validate_python(result)
        return result

    def tool_result_data(self) -> dict[str, object]:
        return {
            **self.serialize(),
            "handle_type": type(self).__name__,
            "handle_states": handle_states(self).projection(),
            "operation": "work",
        }

    async def read_current(self) -> bool | None:
        return await read_current_fields(self, self.work_item_id)

    @property
    def refs(self) -> tuple[object, ...]:
        """The items this WorkItem cites, in the order ``[Handles]`` shows them.

        A ref is the message view bound for its id, when there is one. A ref no
        bound view holds is an ``UnlocatedWorkRef`` in its place.
        """

        ctx = get_sandbox_ctx_optional()
        resolved: list[object] = []
        for record in self.ref_records:
            message_id = str(record.get("message_id") or "")
            item = None if ctx is None else ctx.visible_message(message_id)
            resolved.append(
                item if item is not None else UnlocatedWorkRef(message_id=message_id)
            )
        return tuple(resolved)

    def _command_payload(self, **fields: object) -> JsonObject:
        return validate_json_object_projection(
            {
                "context_id": self.context_id,
                "work_item_id": self.work_item_id,
                **fields,
            },
            location="WorkItemHandle command payload",
        )

    def _apply_work_item(self, result: object, *, operation: str) -> None:
        if not isinstance(result, dict):
            raise RuntimeError(
                f"{operation}: expected a WorkItem view mapping; "
                f"value_type={type(result).__name__!r}"
            )
        result_map = {str(key): value for key, value in result.items()}
        raw_item = result_map.get("work_item", result_map)
        if not isinstance(raw_item, dict):
            raise RuntimeError(
                f"{operation}: response lacks work_item mapping; result={result_map!r}"
            )
        item = {str(key): value for key, value in raw_item.items()}
        self.goal = str(item.get("goal") or self.goal)
        self.done_when = claim_clauses(item.get("done_when"))
        self.phase = str(item.get("phase") or self.phase)
        raw_refs = item.get("ref_records")
        if isinstance(raw_refs, list | tuple):
            self.ref_records = tuple(
                validate_json_object_projection(
                    ref,
                    location="WorkItemHandle refs",
                )
                for ref in raw_refs
                if isinstance(ref, dict)
            )
        self.ref_displays = _text_tuple(item.get("ref_displays"))
        raw_wait = item.get("waiting_for")
        self.waiting_for = (
            validate_json_object_projection(raw_wait, location="WorkItem wait")
            if isinstance(raw_wait, dict)
            else None
        )
        raw_progress = item.get("progress")
        self.progress = raw_progress if isinstance(raw_progress, str) else None
        raw_result = item.get("result")
        self.result = (
            validate_json_object_projection(raw_result, location="WorkItem result")
            if isinstance(raw_result, dict)
            else None
        )

    start: ClassVar[type[HandleTool]] = _work_tools.start
    complete: ClassVar[type[HandleTool]] = _work_tools.complete
    update: ClassVar[type[HandleTool]] = _work_tools.update
    cancel: ClassVar[type[HandleTool]] = _work_tools.cancel


def _text_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        return ()
    return tuple(item for item in value if isinstance(item, str))


__all__ = ["UnlocatedWorkRef", "WorkItemHandle", "WorkItemNotCompleted"]
